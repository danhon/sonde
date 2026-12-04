from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx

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
    reply_parent: str | None | bool = True,
) -> dict:
    return {
        "did": did, "direction": direction, "kind": kind,
        "uri": f"at://{did}/app.bsky.feed.post/{key}", "subject": subject,
        "thread": thread, "occurred_at": when or NOW.isoformat(),
        "reply_parent": (subject if reply_parent is True else reply_parent) if kind == "reply" else None,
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


def test_reply_targets_follow_the_parent_and_preserve_unconfirmed_history(client):
    async def seed():
        await store.set_meta("subject_did", OPERATOR)
        root, comment = post("root"), post("comment")
        did = "did:plc:replier"
        await store.record_interactions([
            response(did, "reply", root, "legacy", thread=root, reply_parent=None),
            response(did, "reply", root, "nested", thread=root,
                     reply_parent=post("stranger", "did:plc:stranger")),
            response(did, "reply", root, "direct", thread=root, reply_parent=comment),
            response(did, "reply", post("unverified"), "old", reply_parent=None),
        ])

    client.portal.call(seed)
    report = client.get("/post-responses").context
    assert [(row["rkey"], row["replies"]) for row in report["posts"]] == [("comment", 1)]
    assert report["summary"]["unconfirmed"] == 2
    assert report["summary"]["total"] == 1
    legacy = client.get("/post-responses?order=historical").context
    assert [(row["rkey"], row["total"], row["unconfirmed"]) for row in legacy["posts"]] == [
        ("root", 0, 1), ("unverified", 0, 1),
    ]
    history = client.get("/post-responses/root").context
    assert history["post"]["unconfirmed"] == 1
    assert history["responders"] == []
    assert client.get("/post-responses/unverified").status_code == 200
    answer = client.get("/post-responses/comment").context
    assert answer["responders"][0]["replies"] == 1


def test_report_distinguishes_observed_counts_covered_zeros_and_unknown_days(client):
    today = NOW.replace(hour=0, minute=0, second=0)
    start = today - timedelta(days=4)
    when = (today - timedelta(days=2)).isoformat()

    async def seed():
        await store.set_meta("subject_did", OPERATOR)
        await store.set_meta("interactions_inbound_synced_to_coverage", json.dumps({
            "intervals": [[start.isoformat(), (start + timedelta(days=1)).isoformat()]],
            "outcome": "gap",
        }))
        await store.record_interactions([
            response("did:plc:person", "like", post("one"), "1", when=when),
            response("did:plc:person", "like", post("two"), "2", when=when),
            response("did:plc:person", "like", post("future"), "3", when=(NOW + timedelta(days=2)).isoformat()),
        ])

    client.portal.call(seed)
    result = client.get("/post-responses?days=7").context
    assert [result["summary"][key] for key in ("posts", "people", "total")] == [2, 1, 2]
    days = {str(bucket["start"]): (bucket["total"], bucket["covered"]) for bucket in result["trend"]}
    assert days[str(start.date())] == (0, True)
    assert days[str((start - timedelta(days=1)).date())] == (0, False)
    assert days[str((today - timedelta(days=2)).date())] == (2, False)


def test_filtering_and_sorting_people_preserves_post_totals_and_navigation(client):
    async def seed():
        await store.set_meta("subject_did", OPERATOR)
        await store.upsert_actor(actor("did:plc:a", handle="zed.test"))
        await store.upsert_actor(actor("did:plc:z", handle="a.test"))
        await store.mark_seen("did:plc:a", 0)
        await store.mark_seen("did:plc:z", 0)
        await store.record_interactions([
            response("did:plc:a", "like", post("discussion"), "1"),
            response("did:plc:a", "reply", post("discussion"), "2"),
            response("did:plc:z", "reply", post("discussion"), "3"),
            response("did:plc:unknown", "reply", post("discussion"), "4"),
        ])

    client.portal.call(seed)
    result = client.get("/post-responses/discussion?days=7&order=latest&list_page=2&kind=replies&audience=current&responder_order=profile")
    assert result.context["post"]["total"] == 4
    assert result.context["matched_people"] == 2
    assert [row["handle"] for row in result.context["responders"]] == ["a.test", "zed.test"]
    assert "/post-responses?days=7&amp;order=latest&amp;page=2" in result.text


def test_preview_load_is_opt_in_bounded_and_uses_the_existing_cache(client, monkeypatch):
    from sonde.api import client as client_module

    real = client_module.BlueskyClient
    calls = []
    valid = False

    def get_posts(request):
        uris = request.url.params.get_list("uris")
        calls.append(uris)
        data = {"posts": [{"uri": uris[0], "record": {"text": "Actual post text"}}]} if valid else {}
        return httpx.Response(200, json=data)

    monkeypatch.setattr(client_module, "BlueskyClient", lambda **kwargs: real(
        transport=httpx.MockTransport(get_posts), **kwargs,
    ))
    client.portal.call(store.set_meta, "subject_did", OPERATOR)
    client.portal.call(store.record_interactions, [
        response("did:plc:person", "like", post(f"post-{i:02}"), str(i)) for i in range(30)
    ])
    assert client.get("/post-responses").status_code == 200
    assert calls == []
    rejected = client.post("/post-responses?days=7", headers={"sec-fetch-site": "same-site"})
    assert rejected.status_code == 403 and calls == []
    failure = client.post("/post-responses?days=7")
    assert failure.status_code == 200
    assert "couldn’t load post text" in failure.text
    assert client.portal.call(store.post_previews, [post("post-00")]) == {}
    valid = True
    response_page = client.post("/post-responses?days=7")
    assert len(calls) == 2 and all(len(batch) == 25 for batch in calls)
    assert "Actual post text" in response_page.text
    assert client.portal.call(store.post_previews, [post("post-00"), post("post-01")]) == {
        post("post-00"): "Actual post text", post("post-01"): None,
    }
    client.post("/post-responses?days=7")
    assert len(calls) == 2
    assert client.post("/post-responses/unseen").status_code == 404
    assert len(calls) == 2
