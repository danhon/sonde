"""Instant email when a verified account follows.

Most of these are about the ways an alerting feature is worse than no alerting
feature: emailing about the past on deploy, emailing twice, emailing once per
person, or failing silently.
"""

import pytest

from sonde.config import settings
from sonde.db import store
from sonde.notify import alerts
from tests.fakes import actor, verified


@pytest.fixture(autouse=True)
async def _db(tmp_path):
    store.set_db_path(str(tmp_path / "alerts.db"))
    await store.connect()
    yield
    await store.close()
    store.set_db_path(None)


def configure(monkeypatch, **values) -> None:
    """Settings is a frozen dataclass, so its fields are patched through the
    instance dict — plain setattr raises, and patching the class is silently
    shadowed by the values the dataclass already wrote per instance."""
    for name, value in values.items():
        monkeypatch.setitem(settings.__dict__, name, value)


@pytest.fixture(autouse=True)
def _configured(monkeypatch):
    """SMTP present and alerting on, unless a test says otherwise."""
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_USERNAME", "sonde@example.com")
    monkeypatch.setenv("NOTIFY_TO", "me@example.com")
    configure(
        monkeypatch,
        enable_verified_alerts=True,
        verified_alert_to="",
        verified_alert_lookback_hours=48,
        verified_alert_max_listed=10,
    )


@pytest.fixture
def outbox(monkeypatch):
    """Capture sends instead of making them."""
    sent = []

    async def fake_send(rows):
        sent.append(list(rows))
        return True

    monkeypatch.setattr(alerts, "send", fake_send)
    return sent


async def arrival(did: str, *, is_verified=True, event="followed", **extra) -> None:
    profile = verified(did, **extra) if is_verified else actor(did, **extra)
    await store.upsert_actor(profile)
    await store.mark_seen(did, 0)
    await store.add_event(did, event)
    await store.commit()


async def started() -> None:
    """Pretend alerting has been on for a while, with no backlog."""
    await store.set_meta(alerts.WATERMARK_KEY, "0")


# ------------------------------------------------------ what earns an email

async def test_a_verified_arrival_is_emailed(outbox):
    await started()
    await arrival("did:plc:v")

    result = await alerts.run_alerts()
    assert result["sent"] == 1
    assert [r["did"] for r in outbox[0]] == ["did:plc:v"]


async def test_an_unverified_arrival_is_not(outbox):
    await started()
    await arrival("did:plc:plain", is_verified=False)

    assert (await alerts.run_alerts())["sent"] == 0
    assert outbox == []


async def test_a_trusted_verifier_counts_even_without_a_verification_record(outbox):
    """Being followed by an outlet that verifies others is exactly the news."""
    await started()
    await store.upsert_actor(actor(
        "did:plc:nyt",
        verification={"verifiedStatus": "none", "trustedVerifierStatus": "valid",
                      "verifications": []},
    ))
    await store.mark_seen("did:plc:nyt", 0)
    await store.add_event("did:plc:nyt", "followed")
    await store.commit()

    assert (await alerts.run_alerts())["sent"] == 1


async def test_a_verified_account_coming_back_is_news_again(outbox):
    """The claim table keys on the event, not the person, for this reason."""
    await started()
    await arrival("did:plc:v")
    await alerts.run_alerts()

    await store.add_event("did:plc:v", "returned")
    await store.commit()
    assert (await alerts.run_alerts())["sent"] == 1
    assert "returned" in alerts.render_text(outbox[1])


async def test_departures_are_never_alerted(outbox):
    await started()
    await arrival("did:plc:v", event="departed")
    assert (await alerts.run_alerts())["sent"] == 0


async def test_a_hidden_follower_does_not_reach_the_inbox(outbox):
    """Something the moderation lists removed from every table stays removed."""
    await started()
    await arrival("did:plc:spam")
    await store.set_ignored("did:plc:spam", True, reason="moderation")
    await store.commit()

    assert (await alerts.run_alerts())["sent"] == 0


async def large_arrival(did: str, followers: int) -> None:
    """An unverified account whose follower count has been fetched."""
    await arrival(did, is_verified=False)
    await store.apply_detailed_profile(did, actor(did, followersCount=followers))
    await store.commit()


async def test_a_large_unverified_arrival_is_emailed(outbox):
    """Notable includes large accounts, not only verified ones (GLOSSARY)."""
    await started()
    await large_arrival("did:plc:big", 10_001)

    assert (await alerts.run_alerts())["sent"] == 1
    assert [r["did"] for r in outbox[0]] == ["did:plc:big"]


async def test_the_email_says_why_each_arrival_is_notable(outbox):
    """The email covers large accounts too, so it says "notable", not
    "verified", and gives each person's reason."""
    await started()
    await large_arrival("did:plc:big", 25_400)
    await arrival("did:plc:v")
    await alerts.run_alerts()

    body = alerts.render_text(outbox[0])
    assert body.startswith("2 notable accounts just followed you.")
    assert "verified followers" not in body
    assert "about 25k followers" in body
    assert "· verified" in body


async def test_a_large_unverified_arrival_links_to_their_page_not_verified(outbox):
    """/verified lists verified followers; a large account isn't on it."""
    await started()
    await large_arrival("did:plc:big", 25_400)
    await alerts.run_alerts()

    last = alerts.render_text(outbox[0]).splitlines()[-1]
    assert last == f"https://{settings.service_host}/followers/did:plc:big"


async def test_a_verified_arrival_still_links_to_verified(outbox):
    await started()
    await arrival("did:plc:v")
    await alerts.run_alerts()

    last = alerts.render_text(outbox[0]).splitlines()[-1]
    assert last == f"https://{settings.service_host}/verified"


async def test_exactly_ten_thousand_followers_is_not_large(outbox):
    await started()
    await large_arrival("did:plc:edge", 10_000)

    assert (await alerts.run_alerts())["sent"] == 0
    assert outbox == []


async def test_the_large_account_threshold_is_a_setting(outbox, monkeypatch):
    configure(monkeypatch, large_account_followers=500)
    await started()
    await large_arrival("did:plc:mid", 501)

    assert (await alerts.run_alerts())["sent"] == 1


async def test_a_hidden_large_account_does_not_reach_the_inbox(outbox):
    await started()
    await large_arrival("did:plc:bigspam", 50_000)
    await store.set_ignored("did:plc:bigspam", True, reason="moderation")
    await store.commit()

    assert (await alerts.run_alerts())["sent"] == 0


# ------------------------------------------------- never report the past

async def test_the_first_enabled_run_alerts_nothing_that_came_before_it(outbox):
    """Deploying this must not email about every verified follower of the week."""
    await arrival("did:plc:earlier")

    assert (await alerts.run_alerts())["sent"] == 0
    assert outbox == []
    assert await store.get_meta(alerts.WATERMARK_KEY) is not None


async def test_arrivals_after_the_watermark_do_get_through(outbox):
    await arrival("did:plc:earlier")
    await alerts.run_alerts()          # stamps the watermark

    await arrival("did:plc:later")
    assert (await alerts.run_alerts())["sent"] == 1
    assert [r["did"] for r in outbox[0]] == ["did:plc:later"]


async def test_a_disabled_run_stamps_no_watermark(monkeypatch, outbox):
    """Switching alerting on months later must be quiet, not retroactive."""
    configure(monkeypatch, enable_verified_alerts=False)
    await arrival("did:plc:v")

    assert (await alerts.run_alerts())["skipped"] == "disabled"
    assert await store.get_meta(alerts.WATERMARK_KEY) is None


async def test_smtp_being_unconfigured_also_stamps_nothing(monkeypatch, outbox):
    monkeypatch.delenv("SMTP_HOST")
    await arrival("did:plc:v")

    assert (await alerts.run_alerts())["skipped"] == "SMTP not configured"
    assert await store.get_meta(alerts.WATERMARK_KEY) is None


async def test_arrivals_older_than_the_lookback_are_left_to_the_digest(monkeypatch, outbox):
    """A week of downtime comes back with today's news, not the whole backlog."""
    await started()
    await arrival("did:plc:stale")
    db = await store._db()
    await db.execute("UPDATE follow_events SET detected_at = '2020-01-01T00:00:00+00:00'")
    await store.commit()

    assert (await alerts.run_alerts())["sent"] == 0


# ------------------------------------------------------------- exactly once

async def test_the_same_arrival_is_never_emailed_twice(outbox):
    await started()
    await arrival("did:plc:v")

    assert (await alerts.run_alerts())["sent"] == 1
    assert (await alerts.run_alerts())["sent"] == 0
    assert len(outbox) == 1


async def test_a_burst_is_one_email_not_one_each(outbox):
    await started()
    for i in range(12):
        await arrival(f"did:plc:v{i}")

    result = await alerts.run_alerts()
    assert result["sent"] == 12
    assert len(outbox) == 1


async def test_a_burst_names_some_and_counts_the_rest(outbox):
    await started()
    for i in range(12):
        await arrival(f"did:plc:v{i}")
    await alerts.run_alerts()

    body = alerts.render_text(outbox[0], limit=10)
    assert "and 2 more" in body
    assert alerts.subject(outbox[0]) == "sonde: 12 notable followers"


# ------------------------------------------------------------- when it fails

async def test_a_failed_send_is_retried_on_the_next_run(monkeypatch, outbox):
    await started()
    await arrival("did:plc:v")

    async def boom(rows):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(alerts, "send", boom)
    result = await alerts.run_alerts()
    assert result["status"] == "failed" and result["pending"] == 1

    monkeypatch.setattr(alerts, "send", _capture(outbox))
    assert (await alerts.run_alerts())["retried"] == 1
    assert len(outbox) == 1


def _capture(outbox):
    async def fake_send(rows):
        outbox.append(list(rows))
        return True
    return fake_send


async def test_a_permanently_broken_mailer_gives_up_rather_than_retrying_forever(
    monkeypatch, outbox
):
    await started()
    await arrival("did:plc:v")

    async def boom(rows):
        raise RuntimeError("nope")

    monkeypatch.setattr(alerts, "send", boom)
    for _ in range(store.ALERT_MAX_ATTEMPTS):
        await alerts.run_alerts()

    # Attempts exhausted: it stops trying, and stops finding it.
    monkeypatch.setattr(alerts, "send", _capture(outbox))
    assert (await alerts.run_alerts())["sent"] == 0
    assert len(await store.abandoned_alerts()) == 1


async def test_the_digest_reports_what_alerting_gave_up_on(monkeypatch, outbox):
    """A dead mailer must not look like a quiet week."""
    from sonde.notify import digest as dg

    await started()
    await arrival("did:plc:v")

    async def boom(rows):
        raise RuntimeError("nope")

    monkeypatch.setattr(alerts, "send", boom)
    for _ in range(store.ALERT_MAX_ATTEMPTS):
        await alerts.run_alerts()

    d = await dg.gather()
    assert any("abandoned" in p for p in d.problems)
    assert d.worth_sending is True


# ------------------------------------------------------------ what it says

async def test_the_email_names_the_issuer(outbox):
    await started()
    await arrival("did:plc:v", issuer="nytimes.com")
    await alerts.run_alerts()

    assert "verified by nytimes.com" in alerts.render_text(outbox[0])


async def test_the_email_links_both_to_sonde_and_to_bluesky(outbox):
    await started()
    await arrival("did:plc:v")
    await alerts.run_alerts()

    body = alerts.render_text(outbox[0])
    assert f"https://{settings.service_host}/followers/did:plc:v" in body
    assert "https://bsky.app/profile/" in body


async def test_a_single_arrival_is_named_in_the_subject(outbox):
    await started()
    await arrival("did:plc:v", handle="ana.example.com")
    await alerts.run_alerts()

    assert alerts.subject(outbox[0]) == "sonde: notable follower — @ana.example.com"


async def test_the_message_is_addressed_and_carries_plain_text(outbox):
    await started()
    await arrival("did:plc:v")
    await alerts.run_alerts()

    message = alerts.build_message(outbox[0])
    assert message["To"] == "me@example.com"
    assert message.get_content_type() == "multipart/alternative"
    assert message.get_body(("plain",)) is not None


async def test_alerts_can_be_addressed_somewhere_other_than_the_digest(monkeypatch, outbox):
    configure(monkeypatch, verified_alert_to="phone@example.com")
    await started()
    await arrival("did:plc:v")
    await alerts.run_alerts()

    assert alerts.build_message(outbox[0])["To"] == "phone@example.com"


# --------------------------------------------- the HTML alternative (sonde#16)

IMG = b"\xff\xd8\xff\xd9"
THUMB = b"\xff\xd8" + b"x" * 1500          # a realistic shrunk avatar


def rows_for(did: str = "did:plc:v") -> list[dict]:
    return [{
        "event_id": 1, "did": did, "event": "followed",
        "detected_at": "2026-11-26T17:09:53.000Z", "handle": "v.bsky.social",
        "display_name": None, "description": None, "followers_count": 10,
        "influence_score": 0.0, "verified_status": "valid",
        "trusted_verifier_status": "none", "verifications": "[]",
        "attempts": 0, "avatar_url": "https://cdn.example/a.jpg",
    }]


async def test_candidates_carry_the_avatar_url(outbox):
    await started()
    await arrival("did:plc:v", avatar="https://cdn.example/a.jpg")
    rows = await store.alert_candidates(
        since_iso="2000-01-01T00:00:00+00:00", after_event_id=0)
    assert rows[0]["avatar_url"] == "https://cdn.example/a.jpg"


def test_the_email_carries_an_html_alternative():
    message = alerts.build_message(rows_for(), {"did:plc:v": IMG})
    assert message.get_body(("html",)) is not None


def test_the_plain_text_part_is_unchanged():
    message = alerts.build_message(rows_for(), {})
    assert (message.get_body(("plain",)).get_content().rstrip("\n")
            == alerts.render_text(rows_for()))


def test_every_avatar_reference_has_its_part_and_vice_versa():
    from sonde.notify.email_html import cid_for

    message = alerts.build_message(rows_for(), {"did:plc:v": IMG})
    html = message.get_body(("html",)).get_content()
    parts = {p["Content-ID"].strip("<>") for p in message.walk()
             if p.get_content_type() == "image/jpeg"}
    assert parts == {cid_for("did:plc:v")}
    assert f"cid:{cid_for('did:plc:v')}" in html


def test_the_message_stays_under_sixty_kb_with_twelve_avatars(monkeypatch):
    configure(monkeypatch, verified_alert_max_listed=12)
    rows = [{**rows_for()[0], "did": f"did:plc:{i}"} for i in range(12)]
    message = alerts.build_message(rows, {r["did"]: THUMB for r in rows})
    images = [p for p in message.walk() if p.get_content_type() == "image/jpeg"]
    assert len(images) == 12
    assert len(message.as_bytes()) < 60_000
