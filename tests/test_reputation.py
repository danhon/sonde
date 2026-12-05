from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sonde.config import settings
from sonde.db import store
from tests.fakes import actor


AS_OF = date(2026, 12, 2)
OPERATOR = "did:plc:operator"


def midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=timezone.utc)


def post(key: str, did: str = OPERATOR) -> str:
    return f"at://{did}/app.bsky.feed.post/{key}"


def event(
    person: str, kind: str, target: str, key: str, *, when: str = "2026-11-15T08:00:00Z",
    parent: str | None = None, thread: str | None = None, direction: str = "inbound",
) -> dict:
    did = f"did:plc:{person}"
    return {
        "did": did, "kind": kind, "subject": target, "uri": post(key, did),
        "reply_parent": parent, "thread": thread, "occurred_at": when, "direction": direction,
    }


def outbound_reply(key: str, root: str) -> dict:
    return {
        **event("other", "reply", post("parent", "did:plc:other"), key, direction="outbound",
                thread=post(root), when="2026-09-01T00:00:00Z"),
        "uri": post(key),
    }


async def notifications(*intervals: tuple[str, str]) -> None:
    await store.set_meta("interactions_inbound_synced_to_coverage", json.dumps({"intervals": intervals}))


async def test_sustained_attention_uses_distinct_posts_and_confirmed_conversations(db, monkeypatch):
    from sonde.db.reputation import reputation_report

    monkeypatch.setitem(settings.__dict__, "respect_no_unauthenticated", True)
    await db.set_meta("subject_did", OPERATOR)
    await db.upsert_actor(actor("did:plc:hidden"))
    await db.mark_seen("did:plc:hidden", 0)
    await db.set_ignored("did:plc:hidden", True)
    await db.upsert_actor(actor("did:plc:private", labels=[{"val": "!no-unauthenticated"}]))
    await db.record_interactions([
        event("repeater", "like", post("alpha"), "like-one"),
        event("repeater", "like", post("beta"), "like-two"),
        event("repeater", "reply", post("unrelated", "did:plc:someone"), "reply-one",
              parent=post("operator-reply"), thread=post("outside-root", "did:plc:someone")),
        event("repeater", "reply", post("alpha"), "reply-two", parent=post("alpha"), thread=post("alpha")),
        event("repeater", "quote", post("alpha"), "quote-one"),
        event("repeater", "repost", post("beta"), "repost-one"),
        event("busy", "reply", post("alpha"), "busy-one", parent=post("alpha"), thread=post("alpha")),
        event("busy", "reply", post("alpha"), "busy-two", parent=post("nested-alpha"), thread=post("alpha")),
        event("busy", "reply", post("historical"), "busy-old", thread=post("historical")),
        event("busy", "reply", post("operator-reply"), "busy-other",
              parent=post("other", "did:plc:someone"), thread=post("operator-reply")),
        event("single", "like", post("alpha"), "single-one"),
        event("single", "like", post("alpha"), "single-two"),
        event("single", "like", post("bad/key"), "single-three"),
        event("single", "repost", post("alpha"), "single-four"),
        event("single", "quote", post("alpha"), "single-five"),
        event("mixed", "like", post("alpha"), "mix-one"),
        event("mixed", "repost", post("beta"), "mix-two"),
        event("outgoing", "like", post("alpha"), "out-one", direction="outbound"),
        event("outgoing", "like", post("beta"), "out-two", direction="outbound"),
        event("hidden", "like", post("alpha"), "hide-one"),
        event("hidden", "like", post("beta"), "hide-two"),
        event("private", "like", post("alpha"), "private-one"),
        event("private", "like", post("beta"), "private-two"),
        event("operator", "like", post("alpha"), "self-one"),
        event("operator", "like", post("beta"), "self-two"),
    ])

    report = await reputation_report(AS_OF)

    assert report["current"]["unconfirmed_replies"] == 1
    for key in ("likes", "replies", "shares"):
        signal = report["signals"][key]
        assert signal["current_count"] == 1
        assert signal["previous_count"] is None
        assert signal["delta"] is None
        person, = signal["current_evidence"]
        assert person["did"] == "did:plc:repeater"
        assert person["units"] == 2
    reply_targets = {e["target_url"] for e in report["signals"]["replies"]["current_evidence"][0]["responses"]}
    assert reply_targets == {
        "https://bsky.app/profile/did:plc:operator/post/alpha",
        "https://bsky.app/profile/did:plc:operator/post/operator-reply",
    }


async def test_stored_outbound_reply_roots_collapse_a_known_conversation(db):
    from sonde.db.reputation import reputation_report

    await db.set_meta("subject_did", OPERATOR)
    await db.record_interactions([
        outbound_reply("nested", "root"),
        event("same", "like", post("root"), "one"),
        event("same", "like", post("nested"), "two"),
        event("same", "reply", post("root"), "first", parent=post("root"), thread=post("root")),
        event("same", "reply", post("nested"), "second", parent=post("nested"), thread=post("nested")),
        event("separate", "like", post("nested"), "one"),
        event("separate", "like", post("unrelated"), "two"),
    ])

    report = await reputation_report(AS_OF)

    responders = report["signals"]["responders"]["current_evidence"]
    assert [person["did"] for person in responders] == ["did:plc:separate"]
    assert report["signals"]["likes"]["current_count"] == 2
    assert report["signals"]["replies"]["current_evidence"] == []


async def test_utc_window_boundary_events_count_once_and_comparisons_are_independent(db):
    from sonde.db.reputation import reputation_summary

    await db.set_meta("subject_did", OPERATOR)
    await notifications(("2026-10-01T00:00:00Z", "2026-12-02T00:00:00Z"))
    await db.record_interactions([
        event("previous", "like", post("first"), "one", when="2026-10-03T00:00:00Z"),
        event("previous", "like", post("second"), "two", when="2026-11-01T23:59:59.999999Z"),
        event("current", "like", post("first"), "one", when="2026-11-02T09:00:00+09:00"),
        event("current", "like", post("second"), "two", when="2026-12-01T23:59:59Z"),
        event("future", "like", post("first"), "one"),
        event("future", "like", post("second"), "two", when="2026-12-02T00:00:00Z"),
        event("historical", "reply", post("first"), "one"),
    ])

    report = await reputation_summary(AS_OF)

    assert (report["previous"]["start"], report["current"]["start"], report["current"]["end"]) == (
        date(2026, 10, 3), date(2026, 11, 2), AS_OF,
    )
    likes = report["signals"]["likes"]
    assert (likes["current_count"], likes["previous_count"], likes["delta"]) == (1, 1, 0)
    shares = report["signals"]["shares"]
    assert (shares["current_count"], shares["previous_count"], shares["delta"]) == (0, 0, 0)
    replies = report["signals"]["replies"]
    assert (replies["current_count"], replies["previous_count"], replies["delta"]) == (None, 0, None)
    combined = report["signals"]["responders"]
    assert (combined["current_count"], combined["previous_count"], combined["delta"]) == (1, 1, None)
    assert report["signals"]["arrivals"]["delta"] is None
    assert likes["href"] == "/reputation?as_of=2026-12-02#likes"


async def test_scan_gaps_keep_captured_counts_and_withhold_the_change(db):
    from sonde.db.reputation import reputation_summary

    await db.set_meta("subject_did", OPERATOR)
    await notifications(
        ("2026-10-03T00:00:00Z", "2026-10-31T23:59:59Z"),
        ("2026-11-01T00:00:00Z", "2026-12-02T00:00:00Z"),
    )
    await db.record_interactions([
        event("previous", "like", post("alpha"), "one", when="2026-10-12T00:00:00Z"),
        event("previous", "like", post("beta"), "two", when="2026-10-13T00:00:00Z"),
    ])

    report = await reputation_summary(AS_OF)

    likes = report["signals"]["likes"]
    assert (likes["current_count"], likes["previous_count"], likes["delta"]) == (0, 1, None)
    assert likes["current_covered"] is True
    assert likes["previous_covered"] is False


async def test_arrival_coverage_requires_real_sweeps_across_each_window(db, monkeypatch):
    from sonde.db.reputation import reputation_summary

    monkeypatch.setitem(settings.__dict__, "head_sweep_minutes", 15)
    monkeypatch.setitem(settings.__dict__, "head_sweep_max_pages", 10)
    start = midnight(date(2026, 10, 3))
    split = midnight(date(2026, 11, 2))
    end = midnight(AS_OF)
    conn = await db._db()
    rows = [("full", start - timedelta(minutes=15), 135, None)]
    for index in range(1, 60 * 24 * 4 + 2):
        when = start + timedelta(minutes=15 * (index - 1))
        # A capped head sweep between two otherwise on-time runs.
        capped = when == split - timedelta(minutes=30)
        rows.append(("head", when, 3 if capped else 1, capped))
    await conn.executemany(
        """INSERT INTO sync_runs (kind, started_at, ended_at, status, completed, pages_fetched, head_capped)
           VALUES (?, ?, ?, 'ok', 1, ?, ?)""",
        [(kind, (when - timedelta(seconds=1)).isoformat(), when.isoformat(), pages, capped)
         for kind, when, pages, capped in rows if when <= end],
    )
    await conn.commit()

    report = await reputation_summary(AS_OF)
    arrivals = report["signals"]["arrivals"]
    assert (arrivals["current_count"], arrivals["previous_count"], arrivals["delta"]) == (0, None, None)

    await conn.execute("UPDATE sync_runs SET head_capped = NULL WHERE head_capped = 1")
    await conn.commit()
    arrivals = (await reputation_summary(AS_OF))["signals"]["arrivals"]
    assert (arrivals["current_count"], arrivals["previous_count"], arrivals["delta"]) == (0, None, None)

    await conn.execute("UPDATE sync_runs SET head_capped = 0 WHERE kind = 'head'")
    await conn.commit()

    arrivals = (await reputation_summary(AS_OF))["signals"]["arrivals"]
    assert (arrivals["current_count"], arrivals["previous_count"], arrivals["delta"]) == (0, 0, 0)


@pytest.fixture
def reputation_client(tmp_path):
    from sonde.web.app import TEMPLATES
    from sonde.web.reputation import create_router

    app = FastAPI()
    app.include_router(create_router(TEMPLATES))
    store.set_db_path(str(tmp_path / "reputation.db"))
    try:
        with TestClient(app) as client:
            try:
                yield client
            finally:
                client.portal.call(store.close)
    finally:
        store.set_db_path(None)


def test_report_opens_period_roster_and_supporting_records(reputation_client, monkeypatch):
    monkeypatch.setitem(settings.__dict__, "large_account_followers", 10_000)

    async def seed():
        await store.set_meta("subject_did", OPERATOR)
        profile = actor("did:plc:proof")
        profile["displayName"] = "Evidence <author>"
        await store.upsert_actor(profile)
        await store.record_interactions([
            event("proof", "quote", post("alpha"), "quote-one"),
            event("proof", "quote", post("beta"), "quote-two"),
        ])
        arrived = "did:plc:arrival"
        profile = actor(arrived, displayName="Important person", followersCount=25_000)
        await store.upsert_actor(profile)
        await store.apply_detailed_profile(arrived, profile)
        await store.mark_seen(arrived, 0, backfilled=True)
        db = await store.connect()
        await db.executemany(
            "INSERT INTO follow_events (did, event, detected_at) VALUES (?, ?, ?)",
            [(arrived, "followed", "2026-11-01T23:59:59.999999Z"),
             (arrived, "departed", "2026-11-02T00:00:00Z"),
             (arrived, "returned", "2026-11-02T00:00:00Z"),
             (arrived, "returned", "2026-12-02T00:00:00Z")],
        )
        await db.commit()

    reputation_client.portal.call(seed)
    response = reputation_client.get("/reputation", params={"as_of": AS_OF.isoformat()})
    assert response.status_code == 200
    assert 'id="shares"' in response.text
    assert "Evidence &lt;author&gt;" in response.text
    assert "https://bsky.app/profile/did:plc:operator/post/alpha" in response.text
    assert "https://bsky.app/profile/did:plc:proof/post/quote-two" in response.text
    assert response.headers["Cache-Control"] == "private, no-store"
    assert 'href="/followers/did:plc:arrival"' in response.text
    assert "25,000 Bluesky followers" in response.text
    arrivals = response.context["report"]["signals"]["arrivals"]
    assert arrivals["current_count"] == arrivals["previous_count"] == 1
    assert "Returned" in response.text


def test_evidence_previews_rosters_and_individual_records_are_bounded(reputation_client):
    async def seed():
        await store.set_meta("subject_did", OPERATOR)
        await store.record_interactions([
            event(f"repeat{n:02}", "quote", post(target), target)
            for n in range(32) for target in ("alpha", "beta")
        ] + [
            event("repeat00", "quote", post("alpha"), f"extra{n:02}", when="2026-11-29T00:00:00Z")
            for n in range(34)
        ])

    reputation_client.portal.call(seed)
    params = {"as_of": AS_OF.isoformat()}
    response = reputation_client.get("/reputation", params=params)
    summary = response.context["report"]["signals"]["shares"]
    assert summary["current_count"] == 32
    assert len(summary["current_evidence"]) == 5
    assert "signal=shares&amp;period=current" in response.text
    prolific = summary["current_evidence"][0]
    assert prolific["response_total"] == 36
    assert len(prolific["responses"]) == 6
    assert {row["target_url"].rsplit("/", 1)[-1] for row in prolific["responses"]} == {"alpha", "beta"}

    params.update(signal="shares", period="current")
    first = reputation_client.get("/reputation", params=params)
    selection = first.context["report"]["selection"]
    assert len(selection["rows"]) == 25
    assert "signal=shares&amp;period=current&amp;page=2" in first.text
    assert "person=did%3Aplc%3Arepeat00" in first.text
    second = reputation_client.get("/reputation", params={**params, "page": 2})
    assert [p["did"] for p in second.context["report"]["selection"]["rows"]] == [
        f"did:plc:repeat{n:02}" for n in range(25, 32)
    ]
    assert 'rel="next"' not in second.text

    detail = reputation_client.get("/reputation", params={**params, "person": "did:plc:repeat00", "page": 2})
    selection = detail.context["report"]["selection"]
    assert len(selection["rows"]) == 11
    assert "https://bsky.app/profile/did:plc:repeat00/post/beta" in detail.text
    assert "https://bsky.app/profile/did:plc:repeat31" not in detail.text


def test_overall_sustained_attention_combines_kinds_and_collapses_known_threads(reputation_client):
    async def seed():
        await store.set_meta("subject_did", OPERATOR)
        await notifications(("2026-10-03T00:00:00Z", "2026-12-02T00:00:00Z"))
        await store.record_interactions([
            event("mixed", "like", post("first"), "like-one"),
            event("mixed", "quote", post("second"), "quote-one"),
            event("same", "like", post("first"), "like-one"),
            event("same", "repost", post("first"), "repost-one"),
            event("same-parent", "like", post("nested"), "like-one"),
            event("same-parent", "reply", post("nested"), "reply-one",
                  parent=post("nested"), thread=post("root")),
            event("same-conversation", "like", post("root"), "like-one"),
            event("same-conversation", "quote", post("nested"), "quote-one"),
            event("actual-repeat", "like", post("first"), "like-one"),
            event("actual-repeat", "like", post("second"), "like-two"),
            event("actual-repeat", "like", post("third"), "like-three"),
            event("actual-repeat", "repost", post("first"), "repost-one"),
            event("actual-repeat", "repost", post("second"), "repost-two"),
        ])

    reputation_client.portal.call(seed)
    params = {"as_of": AS_OF.isoformat()}
    response = reputation_client.get("/reputation", params=params)
    signals = response.context["report"]["signals"]
    assert signals["responders"]["current_count"] == 2
    assert signals["responders"]["delta"] is None
    assert signals["likes"]["delta"] == 1
    assert signals["likes"]["current_count"] == 1
    assert signals["replies"]["current_count"] == 0
    assert signals["shares"]["current_count"] == 1
    assert 'id="responders"' in response.text
    assert "signal=responders&amp;period=current" in response.text

    reputation_client.portal.call(
        store.record_interactions, [outbound_reply(key, f"root-{key}") for key in ("first", "second", "third")],
    )
    response = reputation_client.get("/reputation", params=params)
    assert response.context["report"]["signals"]["responders"]["delta"] == 2

    params.update(signal="responders", period="current")
    roster = reputation_client.get("/reputation", params=params)
    assert [person["did"] for person in roster.context["report"]["selection"]["rows"]] == [
        "did:plc:actual-repeat", "did:plc:mixed",
    ]
    evidence = reputation_client.get("/reputation", params={**params, "person": "did:plc:mixed"})
    assert "https://bsky.app/profile/did:plc:mixed/post/quote-one" in evidence.text
    assert "https://bsky.app/profile/did:plc:operator/post/first" in evidence.text
