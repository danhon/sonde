"""Daily email digest."""

import pytest

from sonde.config import settings
from sonde.db import store
from sonde.notify import digest as dg
from tests.fakes import actor, verified


@pytest.fixture(autouse=True)
async def _db(tmp_path):
    store.set_db_path(str(tmp_path / "digest.db"))
    await store.connect()
    yield
    await store.close()
    store.set_db_path(None)


async def follower(did: str, rank: int = 0, *, score=None, followers=None,
                   is_verified=False) -> None:
    await store.upsert_actor(verified(did) if is_verified else actor(did))
    await store.mark_seen(did, rank)
    db = await store._db()
    await db.execute(
        "UPDATE actors SET influence_score = ?, followers_count = ? WHERE did = ?",
        (score, followers, did),
    )


async def healthy() -> None:
    """A recent successful sweep, so staleness doesn't dominate every test."""
    run_id = await store.start_run("full")
    await store.finish_run(run_id, status="ok", completed=1)


# ------------------------------------------------------ what goes in

async def test_arrivals_are_ranked_by_influence_not_arrival_order():
    await healthy()
    await follower("did:plc:small", 0, score=10, followers=50)
    await follower("did:plc:big", 1, score=90, followers=500_000)
    await store.add_event("did:plc:small", "followed")
    await store.add_event("did:plc:big", "followed")
    await store.commit()

    d = await dg.gather()
    assert [a["did"] for a in d.arrivals] == ["did:plc:big", "did:plc:small"]


async def test_important_arrivals_lead_with_the_reason_and_link_to_evidence():
    await healthy()
    await follower("did:plc:higher-score", score=90, followers=100)
    await follower("did:plc:public-standing", score=20, followers=500_000)
    await store.add_event("did:plc:higher-score", "followed")
    await store.add_event("did:plc:public-standing", "followed")
    await store.commit()

    digest = await dg.gather()
    assert [row["did"] for row in digest.arrivals] == [
        "did:plc:public-standing", "did:plc:higher-score",
    ]
    reason = digest.arrivals[0]["standing_reason"]
    assert "500,000" in reason
    for rendered in (dg.render_text(digest), dg.render_html(digest)):
        assert reason in rendered
        assert "/important-followers?view=arrivals" in rendered


async def test_departures_and_returns_are_separated():
    await healthy()
    await follower("did:plc:gone", 0)
    await follower("did:plc:back", 1)
    await store.add_event("did:plc:gone", "departed", reason="gone")
    await store.add_event("did:plc:back", "returned")
    await store.commit()

    d = await dg.gather()
    assert [x["did"] for x in d.departures] == ["did:plc:gone"]
    assert [x["did"] for x in d.returns] == ["did:plc:back"]


async def test_events_outside_the_window_are_excluded():
    await healthy()
    await follower("did:plc:old", 0)
    db = await store._db()
    await db.execute(
        "INSERT INTO follow_events (did, event, detected_at) VALUES (?,?,?)",
        ("did:plc:old", "followed", "2020-01-01T00:00:00+00:00"),
    )
    await store.commit()

    assert (await dg.gather()).arrivals == []


# ---------------------------------------------- when it sends

async def test_a_quiet_day_sends_nothing():
    """A daily 'nothing happened' email trains you to ignore the one that matters."""
    await healthy()
    d = await dg.gather()
    assert d.has_news is False
    assert d.worth_sending is False


async def test_a_broken_day_always_sends_even_with_no_news():
    """Silence is ambiguous — did nothing happen, or did the app die?"""
    await store.set_meta("needs_review_count", "213")
    d = await dg.gather()

    assert d.has_news is False
    assert d.worth_sending is True
    assert any("held for review" in p for p in d.problems)


async def test_a_stale_sweep_is_reported():
    """Never having swept, and not having swept lately, are both worth an email."""
    d = await dg.gather()
    assert any("ever completed successfully" in p for p in d.problems)


async def test_an_overdue_sweep_is_reported():
    from datetime import datetime, timedelta, timezone

    run_id = await store.start_run("full")
    await store.finish_run(run_id, status="ok", completed=1)
    db = await store._db()
    long_ago = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
    await db.execute("UPDATE sync_runs SET ended_at = ? WHERE id = ?", (long_ago, run_id))
    await store.commit()

    d = await dg.gather()
    assert any("Last successful sweep was" in p for p in d.problems)


async def test_a_failed_run_is_reported():
    await healthy()
    run_id = await store.start_run("hydrate")
    await store.finish_run(run_id, status="failed", error="boom")
    d = await dg.gather()
    assert any("hydrate run failed" in p for p in d.problems)


async def test_auth_configured_but_failing_is_reported(monkeypatch):
    from sonde.api import auth as auth_module

    monkeypatch.setattr(
        auth_module.authenticator, "status",
        lambda: {"configured": True, "authenticated": False,
                 "handle": None, "error": "createSession returned 401"},
    )
    await healthy()
    d = await dg.gather()
    assert any("not authenticating" in p for p in d.problems)


# ------------------------------------------------------- rendering

async def test_the_subject_summarises_the_day():
    await healthy()
    await follower("did:plc:a", 0, score=50)
    await follower("did:plc:b", 1, score=40)
    await store.add_event("did:plc:a", "followed")
    await store.add_event("did:plc:b", "departed")
    await store.commit()

    subject = (await dg.gather()).subject
    assert "+1" in subject and "-1" not in subject


async def test_departures_do_not_count_as_news():
    """The digest only reports additions and the total — departures stay silent."""
    await healthy()
    await follower("did:plc:gone", 0)
    await store.add_event("did:plc:gone", "departed", reason="gone")
    await store.commit()

    d = await dg.gather()
    assert d.departures  # still gathered, just not reported
    assert d.has_news is False
    assert d.worth_sending is False


async def test_departures_are_absent_from_rendered_bodies():
    await healthy()
    await follower("did:plc:gone", 0)
    await store.add_event("did:plc:gone", "departed", reason="gone")
    await store.commit()

    d = await dg.gather()
    assert "DEPARTED" not in dg.render_text(d)
    assert "DEPARTED" not in dg.render_html(d)


async def test_problems_lead_the_body():
    await store.set_meta("needs_review_count", "5")
    body = dg.render_text(await dg.gather())
    assert body.index("NEEDS ATTENTION") < 40


async def test_both_follower_numbers_appear():
    """Tracked never equals reported; the email must not imply otherwise."""
    await healthy()
    await follower("did:plc:a", 0)
    await store.set_meta("followers_reported", "11451")

    body = dg.render_text(await dg.gather())
    assert "11,451 reported" in body
    assert "permanent" in body


async def test_long_lists_are_truncated_rather_than_dumped():
    await healthy()
    for i in range(60):
        did = f"did:plc:n{i}"
        await follower(did, i, score=float(i))
        await store.add_event(did, "followed")
    await store.commit()

    body = dg.render_text(await dg.gather(), limit=25)
    assert "and 35 more" in body


async def test_the_message_is_addressed_and_has_plain_and_html_parts(monkeypatch):
    monkeypatch.setattr(settings.__class__, "smtp_username", "sonde@example.com",
                        raising=False)
    await healthy()
    message = dg.build_message(await dg.gather())
    assert message["Subject"].startswith("sonde:")
    assert message.get_content_type() == "multipart/alternative"
    assert message.get_body(("plain",)).get_content_type() == "text/plain"
    assert message.get_body(("html",)).get_content_type() == "text/html"


async def test_arrival_names_link_to_their_sonde_entry(monkeypatch):
    monkeypatch.setattr(settings.__class__, "service_host", "sonde.example.com",
                        raising=False)
    await healthy()
    await follower("did:plc:a", 0, score=50)
    await store.add_event("did:plc:a", "followed")
    await store.commit()

    html = dg.render_html(await dg.gather())
    assert 'href="https://sonde.example.com/followers/did:plc:a"' in html


# ---------------------------------------------------------- sending

async def test_nothing_is_sent_without_smtp_configured():
    await healthy()
    await follower("did:plc:a", 0)
    await store.add_event("did:plc:a", "followed")
    await store.commit()

    result = await dg.run_digest()
    assert result["sent"] is False
    assert result["arrivals"] == 1


async def test_a_quiet_day_records_why_it_skipped():
    await healthy()
    result = await dg.run_digest()
    assert result["skipped"] == "nothing to report"


async def test_forcing_a_send_bypasses_the_quiet_check():
    await healthy()
    sent = []

    async def fake_send(digest):
        sent.append(digest)
        return True

    original = dg.send
    dg.send = fake_send
    try:
        result = await dg.run_digest(force=True)
    finally:
        dg.send = original

    assert result["sent"] is True
    assert len(sent) == 1


# ------------------------------------- notable likes and reposts (sonde#11)

POST_A = "at://did:plc:me/app.bsky.feed.post/aaa"
POST_B = "at://did:plc:me/app.bsky.feed.post/bbb"


def hours_ago(hours: float) -> str:
    from datetime import datetime, timedelta, timezone

    when = datetime.now(timezone.utc) - timedelta(hours=hours)
    return when.isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def someone(did: str, *, is_verified=False, followers=None) -> None:
    """An account that isn't a follower: likes come from strangers too."""
    await store.upsert_actor(verified(did) if is_verified else actor(did))
    db = await store._db()
    await db.execute("UPDATE actors SET followers_count = ? WHERE did = ?",
                     (followers, did))
    await store.commit()


async def interacted(did: str, kind: str, post: str, when: str) -> None:
    await store.record_interactions([{
        "did": did, "direction": "inbound", "kind": kind,
        "uri": f"at://{did}/app.bsky.feed.{kind}/{when}",
        "subject": post, "occurred_at": when,
    }])


def notable_section(body: str) -> str:
    """The digest's notable likes and reposts section, up to the next blank line."""
    start = body.index("NOTABLE LIKES AND REPOSTS YESTERDAY")
    end = body.find("\n\n", start)
    return body[start:end if end != -1 else None]


async def test_notable_likes_and_reposts_are_listed_grouped_by_post():
    await healthy()
    await someone("did:plc:v", is_verified=True)
    await someone("did:plc:big", followers=25_400)
    await store.save_post_previews({POST_A: "First line of A\nsecond line",
                                    POST_B: "Post B"})
    await interacted("did:plc:v", "like", POST_A, hours_ago(3))
    await interacted("did:plc:big", "repost", POST_B, hours_ago(2))
    await interacted("did:plc:big", "like", POST_A, hours_ago(1))

    section = notable_section(dg.render_text(await dg.gather()))

    assert "NOTABLE LIKES AND REPOSTS YESTERDAY (3)" in section
    lines = section.splitlines()
    a = lines.index("  “First line of A”")
    b = lines.index("  “Post B”")
    assert "second line" not in section
    assert lines[a + 1] == "    https://bsky.app/profile/did:plc:me/post/aaa"
    under_a = lines[a + 2:b] if a < b else lines[a + 2:]
    assert len(under_a) == 2
    assert any("verified" in l and "liked" in l and "PT" in l for l in under_a)
    assert any("about 25k followers" in l and "liked" in l for l in under_a)
    assert "reposted" in lines[b + 2]


async def test_hidden_and_ordinary_accounts_and_older_likes_are_left_out():
    await healthy()
    await someone("did:plc:v", is_verified=True)
    await someone("did:plc:ten", followers=10_000)
    await someone("did:plc:plain", followers=50)
    await follower("did:plc:hidden", 0, is_verified=True)
    await store.set_ignored("did:plc:hidden", True, reason="moderation")
    await interacted("did:plc:v", "like", POST_A, hours_ago(30))
    await interacted("did:plc:ten", "like", POST_A, hours_ago(2))
    await interacted("did:plc:plain", "repost", POST_A, hours_ago(2))
    await interacted("did:plc:hidden", "like", POST_A, hours_ago(2))
    await store.commit()

    d = await dg.gather()
    assert d.notable_interactions == []
    assert "NOTABLE LIKES AND REPOSTS" not in dg.render_text(d)
    assert d.worth_sending is False


async def test_notable_likes_alone_make_the_digest_worth_sending():
    await healthy()
    await someone("did:plc:v", is_verified=True)
    await interacted("did:plc:v", "like", POST_A, hours_ago(2))

    d = await dg.gather()
    assert d.worth_sending is True
    html = dg.render_html(d)
    assert "NOTABLE LIKES AND REPOSTS YESTERDAY (1)" in html
    assert 'href="https://bsky.app/profile/did:plc:me/post/aaa"' in html


async def given_up_like(did: str) -> None:
    """A like alert that used up every attempt."""
    await interacted(did, "like", POST_A, hours_ago(2))
    rows = await store.notable_interactions_since(hours_ago(3))
    for _ in range(store.ALERT_MAX_ATTEMPTS):
        await store.claim_interaction_alerts(rows)
    await store.mark_interaction_alerts_failed(
        [r["interaction_id"] for r in rows], "smtp down")


async def test_given_up_like_and_repost_alerts_are_reported():
    await healthy()
    await someone("did:plc:v", is_verified=True)
    await given_up_like("did:plc:v")

    problems = (await dg.gather()).problems
    assert any("1 like and repost alert" in p and "@" in p for p in problems), problems


async def test_given_up_alerts_of_both_kinds_are_reported():
    await healthy()
    await follower("did:plc:arr", 0, is_verified=True)
    await store.add_event("did:plc:arr", "followed")
    await store.commit()
    event_id = await store.max_event_id()
    for _ in range(store.ALERT_MAX_ATTEMPTS):
        await store.claim_alerts([{"event_id": event_id, "did": "did:plc:arr"}])
    await someone("did:plc:v", is_verified=True)
    await given_up_like("did:plc:v")

    problems = (await dg.gather()).problems
    assert any("arrival alert" in p for p in problems), problems
    assert any("like and repost alert" in p for p in problems), problems


async def test_a_subject_with_only_notable_likes_says_so_with_counts_only():
    await healthy()
    await someone("did:plc:v", is_verified=True)
    await someone("did:plc:big", followers=25_400)
    await interacted("did:plc:v", "like", POST_A, hours_ago(3))
    await interacted("did:plc:big", "like", POST_A, hours_ago(2))
    await interacted("did:plc:big", "repost", POST_B, hours_ago(1))

    subject = (await dg.gather()).subject

    assert "no change" not in subject
    assert "2 notable likes, 1 repost" in subject
    assert "did:plc" not in subject and "@" not in subject


async def test_alerts_given_up_before_the_digest_window_are_not_reported_again():
    await healthy()
    await follower("did:plc:arr", 0, is_verified=True)
    await store.add_event("did:plc:arr", "followed")
    await store.commit()
    event_id = await store.max_event_id()
    for _ in range(store.ALERT_MAX_ATTEMPTS):
        await store.claim_alerts([{"event_id": event_id, "did": "did:plc:arr"}])
    await someone("did:plc:v", is_verified=True)
    await given_up_like("did:plc:v")
    db = await store._db()
    await db.execute("UPDATE verified_alerts SET claimed_at = ?", (hours_ago(30),))
    await db.execute("UPDATE interaction_alerts SET claimed_at = ?", (hours_ago(30),))
    await store.commit()

    problems = (await dg.gather()).problems

    assert not any("alert" in p for p in problems), problems
