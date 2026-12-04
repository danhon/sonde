from datetime import datetime, timedelta, timezone

import httpx
import pytest

from sonde.config import settings
from sonde.db import store
from sonde.web.app import create_app
from tests.fakes import actor

NOW = datetime(2026, 12, 2, 20, tzinfo=timezone.utc)


@pytest.fixture
async def client(db, monkeypatch):
    monkeypatch.setattr(store, "utcnow", NOW.isoformat)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="http://sonde.test",
    ) as client:
        yield client


def post_uri(rkey, author="did:plc:me"):
    return f"at://{author}/app.bsky.feed.post/{rkey}"


async def person(name, *, handle=None, private=False, hidden=False):
    did = f"did:plc:{name}"
    labels = [{"val": "!no-unauthenticated"}] if private else []
    await store.upsert_actor(actor(did, handle=handle, labels=labels))
    if hidden:
        await store.mark_seen(did, 0)
        await store.set_ignored(did, True)
    return did


async def reply(did, key, *, days, thread, direction="inbound", when=None, uri=None, kind="reply"):
    uri = uri or post_uri(key, did if direction == "inbound" else "did:plc:me")
    await store.record_interactions([{
        "did": did, "kind": kind, "direction": direction, "uri": uri,
        "thread": post_uri(thread) if thread else None,
        "occurred_at": when or (NOW - timedelta(days=days)).isoformat(),
    }])
    return next(row["id"] for row in await store.interactions_for(did) if row["uri"] == uri)


def section(response, name):
    assert response.status_code == 200
    return response.text.split(f'id="{name}"', 1)[1].split("</section>", 1)[0]


async def change(client, evidence, action, *, revision=0, kind="reply", site="same-origin"):
    return await client.post("/follow-ups/state", data={
        "evidence_id": evidence, "kind": kind, "action": action, "revision": revision,
    }, headers={"Sec-Fetch-Site": site})


async def test_reply_needs_a_later_outbound_reply_to_the_same_person_and_thread(client):
    mira, kit = await person("mira"), await person("kit")
    await reply(mira, "waiting", days=3, thread="same")
    await reply(mira, "old-answer", days=5, thread="same", direction="outbound")
    await reply(mira, "other-thread", days=1, thread="other", direction="outbound")
    await reply(kit, "other-person", days=1, thread="same", direction="outbound")
    await reply(mira, "later-like", days=1, thread="same", direction="outbound", kind="like")
    await reply(kit, "answered", days=4, thread="other")
    await reply(kit, "yes", days=3, thread="other", direction="outbound")

    queue = section(await client.get("/follow-ups"), "reply")

    assert f'/followers/{mira}' in queue
    assert f'https://bsky.app/profile/{mira}/post/waiting' in queue
    assert f'/followers/{kit}' not in queue


async def test_reply_omits_old_unknown_thread_and_future_evidence(client):
    for name, days, thread in [("stale", 31, "root"), ("unknown", 1, None), ("future", -1, "root")]:
        await reply(await person(name), name, days=days, thread=thread)
    recent = await person("recent")
    await reply(recent, "recent", days=29, thread="root", uri="javascript:alert(1)")

    queue = section(await client.get("/follow-ups"), "reply")

    assert f'/followers/{recent}' in queue
    assert 'https://bsky.app/profile/did:plc:me/post/root' in queue
    assert "javascript:" not in queue
    for name in ("stale", "unknown", "future"):
        assert f'/followers/did:plc:{name}' not in queue


async def test_reconnect_needs_a_reciprocal_thread_and_no_recent_reply_activity(client):
    quiet, active, separate, ancient = [await person(name) for name in ("quiet", "active", "separate", "ancient")]
    for did, days in [(quiet, 45), (active, 45), (ancient, 181)]:
        await reply(did, "exchange-in", days=days + 1, thread="exchange")
        await reply(did, f"exchange-{did.rsplit(':', 1)[-1]}", days=days, thread="exchange", direction="outbound")
    await reply(active, "more", days=2, thread=None)
    await reply(quiet, "last-like", days=1, thread="exchange", kind="like")
    await reply(separate, "incoming", days=55, thread="one")
    await reply(separate, "outgoing", days=50, thread="two", direction="outbound")

    queue = section(await client.get("/follow-ups"), "reconnect")

    assert f'/followers/{quiet}' in queue
    assert 'https://bsky.app/profile/did:plc:me/post/exchange-quiet' in queue
    for did in (active, separate, ancient):
        assert f'/followers/{did}' not in queue


async def test_reply_uses_event_time_before_id_even_when_backfills_arrive_late(client):
    did = await person("chronology")
    await reply(did, "recent", days=1, thread="root", when="2026-12-01T22:00:00+02:00")
    await reply(did, "backfill", days=1, thread="root", when="2026-12-01T21:00:00+02:00")

    queue = section(await client.get("/follow-ups"), "reply")

    assert '/post/recent' in queue
    assert '/post/backfill' not in queue
    await reply(did, "equal-instant", days=1, thread="root", direction="outbound", when="2026-12-01T20:00:00Z")
    assert f'/followers/{did}' not in section(await client.get("/follow-ups"), "reply")


async def test_visibility_applies_to_both_follow_up_queues(client, monkeypatch):
    monkeypatch.setitem(settings.__dict__, "respect_no_unauthenticated", True)
    own = await person("own", handle="former-handle.bsky.social")
    await store.set_meta("subject_did", own)
    hidden = await person("hidden", hidden=True)
    private = await person("private", private=True)
    for did in (own, hidden, private):
        await reply(did, f"reciprocal-{did.rsplit(':', 1)[-1]}", days=45, thread="quiet")
        await reply(did, f"out-{did.rsplit(':', 1)[-1]}", days=42, thread="quiet", direction="outbound")

    response = await client.get("/follow-ups")
    assert response.status_code == 200
    for did in (own, hidden, private):
        assert f'/followers/{did}' not in response.text
        await reply(did, f"new-{did.rsplit(':', 1)[-1]}", days=3, thread="new")

    response = await client.get("/follow-ups")
    assert response.status_code == 200
    for did in (own, hidden, private):
        assert f'/followers/{did}' not in response.text


async def test_done_leaves_other_threads_and_later_evidence_eligible(client):
    did = await person("two-threads")
    await reply(did, "other", days=5, thread="other")
    await reply(did, "superseded", days=3, thread="first")
    evidence = await reply(did, "latest", days=2, thread="first")

    queue = section(await client.get("/follow-ups"), "reply")
    assert '/post/latest' in queue
    assert '/post/other' not in queue
    assert (await change(client, evidence, "done")).status_code == 303

    queue = section(await client.get("/follow-ups"), "reply")
    assert '/post/other' in queue
    assert '/post/superseded' not in queue
    assert '/post/latest' not in queue
    await reply(did, "backfilled", days=3, thread="first")
    assert '/post/backfilled' not in section(await client.get("/follow-ups"), "reply")

    await reply(did, "new", days=1, thread="first")
    assert (await change(client, evidence, "done")).status_code == 303
    assert '/post/new' in section(await client.get("/follow-ups"), "reply")


async def test_snooze_retry_is_idempotent_and_snooze_expires_after_seven_days(client, monkeypatch):
    did = await person("later")
    evidence = await reply(did, "snooze", days=1, thread="root")

    assert (await change(client, evidence, "snooze")).status_code == 303
    page = await client.get("/follow-ups")
    assert '/post/snooze' not in section(page, "reply")
    assert '/post/snooze' in section(page, "deferred")
    monkeypatch.setattr(store, "utcnow", (NOW + timedelta(days=2)).isoformat)
    assert (await change(client, evidence, "snooze")).status_code == 303
    monkeypatch.setattr(store, "utcnow", (NOW + timedelta(days=7)).isoformat)
    page = await client.get("/follow-ups")
    assert '/post/snooze' in section(page, "reply")
    assert '/post/snooze' not in section(page, "deferred")


async def test_done_reconnect_can_be_restored_and_cross_site_writes_fail(client):
    did = await person("old-friend")
    await reply(did, "hello", days=41, thread="chat")
    evidence = await reply(did, "back", days=40, thread="chat", direction="outbound")

    assert (await change(client, evidence, "done", kind="reconnect", site="same-site")).status_code == 403
    assert (await change(client, evidence, "unknown", kind="reconnect")).status_code == 422
    assert '/post/back' in section(await client.get("/follow-ups"), "reconnect")
    assert (await change(client, evidence, "done", kind="reconnect")).status_code == 303
    page = await client.get("/follow-ups")
    assert '/post/back' not in section(page, "reconnect")
    assert '/post/back' in section(page, "deferred")
    assert (await change(client, evidence, "restore", kind="reconnect", revision=1)).status_code == 303
    assert (await change(client, evidence, "done", kind="reconnect")).status_code == 303
    assert '/post/back' in section(await client.get("/follow-ups"), "reconnect")


async def test_new_exchange_can_reconnect_after_a_previous_suggestion_was_done(client, monkeypatch):
    did = await person("new-exchange")
    await reply(did, "old-in", days=51, thread="old")
    evidence = await reply(did, "old-out", days=50, thread="old", direction="outbound")
    assert (await change(client, evidence, "done", kind="reconnect")).status_code == 303

    await reply(did, "old-backfill", days=52, thread="old", direction="outbound")
    assert f'/followers/{did}' not in section(await client.get("/follow-ups"), "reconnect")

    await reply(did, "new-in", days=3, thread="new")
    await reply(did, "new-out", days=2, thread="new", direction="outbound")
    assert f'/followers/{did}' not in section(await client.get("/follow-ups"), "reconnect")

    monkeypatch.setattr(store, "utcnow", (NOW + timedelta(days=35)).isoformat)
    assert '/post/new-out' in section(await client.get("/follow-ups"), "reconnect")


async def test_follow_up_queue_pages_preserve_the_other_queue_pages(client):
    for n in range(35):
        did = await person(f"correspondent-{n}")
        await reply(did, f"recent-{n}", days=1, thread=f"recent-{n}")
        quiet = await person(f"quiet-{n}")
        await reply(quiet, f"quiet-in-{n}", days=46, thread=f"quiet-{n}")
        await reply(quiet, f"quiet-out-{n}", days=45, thread=f"quiet-{n}", direction="outbound")

    page = await client.get("/follow-ups?reply_page=2")

    assert '/post/recent-0' in section(page, "reply")
    assert '/post/recent-34' not in section(page, "reply")
    reconnect = section(page, "reconnect")
    assert '/post/quiet-out-34' in reconnect
    assert '/post/quiet-out-0' not in reconnect
    assert 'reply_page=2&amp;reconnect_page=2#reconnect' in reconnect
