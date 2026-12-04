from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from sonde.config import settings
from sonde.db import store
from sonde.web.app import create_app
from tests.fakes import actor

OPERATOR = "did:plc:operator"
NOW = datetime.now(timezone.utc).replace(microsecond=0)


def post(rkey: str, did: str = OPERATOR) -> str:
    return f"at://{did}/app.bsky.feed.post/{rkey}"


def response(
    did: str, kind: str, subject: str | None, key: str, *,
    when: str | None = None, direction: str = "inbound", thread: str | None = None,
) -> dict:
    return {
        "did": did, "direction": direction, "kind": kind,
        "uri": f"at://{did}/app.bsky.feed.post/{key}", "subject": subject,
        "thread": thread, "occurred_at": when or NOW.isoformat(),
    }


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setitem(settings.__dict__, "actor", "operator.bsky.social")
    monkeypatch.setitem(settings.__dict__, "respect_no_unauthenticated", True)
    store.set_db_path(str(tmp_path / "responses.db"))
    try:
        with TestClient(create_app()) as c:
            try:
                yield c
            finally:
                c.portal.call(store.close)
    finally:
        store.set_db_path(None)


def test_groups_visible_direct_responses_by_post_and_counts_people_once(client):
    async def seed():
        await store.set_meta("subject_did", OPERATOR)
        for name in ("current", "former", "other", "hidden", "private"):
            labels = [{"val": "!no-unauthenticated"}] if name == "private" else []
            await store.upsert_actor(actor(f"did:plc:{name}", labels=labels))
        for name in ("current", "former", "hidden"):
            await store.mark_seen(f"did:plc:{name}", 0)
        await store.mark_departed(["did:plc:former"], "unfollow")
        await store.set_ignored("did:plc:hidden", True)
        await store.save_post_previews({post("main"): "Cached post <example>"})
        await store.record_interactions([
            response("did:plc:current", "like", post("main"), "a"),
            response("did:plc:current", "reply", post("main"), "b"),
            response("did:plc:former", "repost", post("main"), "c"),
            response("did:plc:other", "quote", post("main"), "d"),
            response("did:plc:unhydrated", "like", post("main"), "e"),
            response("did:plc:hidden", "like", post("main"), "f"),
            response("did:plc:private", "quote", post("main"), "g"),
            response("did:plc:hidden", "like", post("hidden-only"), "h"),
            response("did:plc:other", "reply", post("main"), "i", direction="outbound"),
            response("did:plc:other", "mention", post("main"), "j"),
            response("did:plc:other", "reply", post("elsewhere", "did:plc:operator2"),
                     "k", thread=post("main")),
            response("did:plc:other", "reply", None, "l", thread=post("main")),
            response("did:plc:other", "like", post("."), "m"),
            response("did:plc:other", "like", post("nested/key"), "n"),
            response("did:plc:other", "like", post("unrelated-collection").replace(
                "app.bsky.feed.post", "app.bsky.feed.generator"), "o"),
        ])

    client.portal.call(seed)
    result = client.get("/post-responses")
    assert result.status_code == 200
    posts = result.context["posts"]
    assert [row["rkey"] for row in posts] == ["main"]
    row = posts[0]
    assert [row[key] for key in (
        "people", "total", "likes", "reposts", "replies", "quotes",
        "current_followers", "former_followers", "other_people", "unknown_people",
    )] == [4, 5, 2, 1, 1, 1, 1, 1, 1, 1]
    assert "Cached post &lt;example&gt;" in result.text
    assert "/post-responses/main?days=30&amp;order=people" in result.text
    assert f"https://bsky.app/profile/{OPERATOR}/post/main" in result.text

    detail = client.get("/post-responses/main")
    assert detail.status_code == 200
    assert detail.context["post"]["total"] == 5
    people = {person["did"]: person for person in detail.context["responders"]}
    assert set(people) == {
        "did:plc:current", "did:plc:former", "did:plc:other", "did:plc:unhydrated",
    }
    assert people["did:plc:current"]["likes"] == people["did:plc:current"]["replies"] == 1
    assert "https://bsky.app/profile/did:plc:other" in detail.text
    assert client.get("/post-responses/hidden-only").status_code == 404
    assert client.get("/post-responses/elsewhere").status_code == 404


def test_uses_the_resolved_operator_and_can_fall_back_to_a_configured_did(client, monkeypatch):
    client.portal.call(store.record_interactions, [
        response("did:plc:replier", "reply", post("candidate"), "one"),
    ])
    result = client.get("/post-responses")
    assert result.status_code == 200
    assert result.context["posts"] == []
    assert "operator’s Bluesky DID" in result.text

    monkeypatch.setitem(settings.__dict__, "actor", OPERATOR)
    result = client.get("/post-responses")
    assert [row["rkey"] for row in result.context["posts"]] == ["candidate"]

    client.portal.call(store.set_meta, "subject_did", "did:plc:resolved")
    result = client.get("/post-responses")
    assert result.context["posts"] == []


def test_the_opt_out_setting_controls_both_counts_and_responders(client, monkeypatch):
    async def seed():
        await store.set_meta("subject_did", OPERATOR)
        private = "did:plc:private"
        await store.upsert_actor(actor(private, labels=[{"val": "!no-unauthenticated"}]))
        await store.record_interactions([response(private, "reply", post("example"), "a")])

    client.portal.call(seed)
    result = client.get("/post-responses")
    assert result.status_code == 200
    assert result.context["posts"] == []
    assert client.get("/post-responses/example").status_code == 404

    monkeypatch.setitem(settings.__dict__, "respect_no_unauthenticated", False)
    result = client.get("/post-responses/example")
    assert result.context["post"]["people"] == 1
    assert result.context["responders"][0]["did"] == "did:plc:private"


def test_rankings_and_window_use_event_counts_and_parsed_timestamps(client):
    async def seed():
        await store.set_meta("subject_did", OPERATOR)
        offset = timezone(timedelta(hours=10))
        old = (NOW - timedelta(days=30, hours=1)).astimezone(offset).isoformat()
        zulu = (NOW - timedelta(days=1)).isoformat().replace("+00:00", "Z")
        earlier_in_offset = (NOW - timedelta(days=1, hours=1)).astimezone(offset).isoformat()
        await store.record_interactions([
            response(f"did:plc:broad{i}", "like", post("by-people"), str(i),
                     when=earlier_in_offset) for i in range(4)
        ] + [
            response("did:plc:loud", "like", post("by-total"), str(i),
                     when=earlier_in_offset) for i in range(5)
        ] + [
            response("did:plc:replier", "reply", post("by-replies"), str(i),
                     when=earlier_in_offset) for i in range(3)
        ] + [
            response("did:plc:new", "like", post("by-latest"), "new", when=zulu),
            response("did:plc:old", "like", post("outside-window"), "old", when=old),
        ])

    client.portal.call(seed)
    for order in ("people", "total", "replies", "latest"):
        result = client.get(f"/post-responses?days=30&order={order}")
        assert result.status_code == 200
        assert result.context["posts"][0]["rkey"] == f"by-{order}"
        assert len(result.context["posts"]) == 4

    result = client.get("/post-responses?days=all")
    assert {row["rkey"] for row in result.context["posts"]} == {
        "by-people", "by-total", "by-replies", "by-latest", "outside-window",
    }
    result = client.get("/post-responses/outside-window?days=30")
    assert result.status_code == 200
    assert result.context["post"]["people"] == 0
    assert result.context["responders"] == []


def test_detail_paginates_people_without_changing_totals_or_the_window(client):
    async def seed():
        await store.set_meta("subject_did", OPERATOR)
        await store.record_interactions([
            response(f"did:plc:person{i:02}", "like", post("discussion"), str(i))
            for i in range(30)
        ])

    client.portal.call(seed)
    first = client.get("/post-responses/discussion?days=7&order=replies")
    assert first.status_code == 200
    assert first.context["post"]["people"] == 30
    assert len(first.context["responders"]) == 25
    assert "?days=7&amp;order=replies&amp;page=2" in first.text

    second = client.get("/post-responses/discussion?days=7&order=replies&page=2")
    assert second.context["post"]["people"] == 30
    assert [person["did"] for person in second.context["responders"]] == [
        "did:plc:person25", "did:plc:person26", "did:plc:person27",
        "did:plc:person28", "did:plc:person29",
    ]
