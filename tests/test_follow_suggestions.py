"""Follow suggestions use only the evidence available in the app's database."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from sonde.config import settings
from sonde.web.app import create_app
from tests.fakes import actor, verified


@pytest.fixture
async def client(db):
    with TestClient(create_app(), base_url="http://sonde.test") as client:
        yield client


def did(name):
    return f"did:plc:{name}"


async def add_profiles(db, *names, followers=()):
    for name in names:
        await db.upsert_actor(actor(did(name)))
        if name in followers:
            await db.mark_seen(did(name), 1)
    await db.commit()


async def following(db, *names):
    await db.replace_my_follows([did(name) for name in names], force=True)


async def known_paths(db, target, *sources):
    await db.save_known_followers(did(target), [did(name) for name in sources])


def suggestions(client, **params):
    response = client.get("/follow-suggestions", params=params)
    assert response.status_code == 200
    return response


async def test_merges_named_graph_paths_and_requires_distinct_visible_sources(db, client, monkeypatch):
    from sonde.web import follow_suggestions

    monkeypatch.setattr(follow_suggestions, "settings", replace(settings, enable_follow_write=True))
    await add_profiles(db, "alice", "bob", "carol", "inactive", "mixed", "duplicate", "former",
                       followers=("mixed", "duplicate", "former"))
    await following(db, "alice", "bob", "carol")
    await db.store_affinity_edges([
        (did("alice"), did("mixed")),
        (did("bob"), did("mixed")),
        (did("alice"), did("duplicate")),
        (did("inactive"), did("duplicate")),
        (did("alice"), did("former")),
        (did("bob"), did("former")),
    ])
    await known_paths(db, "mixed", "alice", "carol")
    await known_paths(db, "duplicate", "alice")
    await db.mark_departed([did("former")], "unfollow")
    await db.commit()

    response = suggestions(client)
    row, = response.context["rows"]
    assert row["did"] == did("mixed")
    assert [p["did"] for p in row["sources"]] == [did("alice"), did("bob"), did("carol")]
    assert [(p["sampled"], p["named"]) for p in row["sources"]] == [(1, 1), (1, 0), (0, 1)]
    assert row["shared_count"] == 3
    assert response.context["coverage"]["sample_sources"] == 2
    assert f'https://bsky.app/profile/{did("mixed")}' in response.text
    assert f'action="/followers/{did("mixed")}/follow"' in response.text


async def test_crossovers_require_exclusive_paths_from_both_active_confirmed_circles(db, client):
    await add_profiles(db, "designsource", "techsource", "bothone", "bothtwo",
                       "unconfirmed", "bridge", "clique", "lopsided", "review")
    await following(db, "designsource", "techsource", "bothone", "bothtwo", "unconfirmed")
    for name in ("Design", "Civic tech", "Retired tag"):
        await db.create_group(name)
    for slug, names in (("design", ("designsource", "bothone", "bothtwo")),
                        ("civic-tech", ("techsource", "bothone", "bothtwo", "unconfirmed")),
                        ("retired-tag", ("designsource",))):
        for name in names:
            await db.tag_actor(slug, did(name))
    await db.archive_group("retired-tag")
    conn = await db._db()
    await conn.execute("UPDATE group_members SET confirmed = NULL WHERE did = ?",
                       (did("unconfirmed"),))
    await known_paths(db, "bridge", "bothone", "designsource", "techsource")
    await known_paths(db, "clique", "bothone", "bothtwo")
    await known_paths(db, "lopsided", "designsource", "bothone")
    await known_paths(db, "review", "designsource", "unconfirmed")

    response = suggestions(client, circle="design", crossover="civic-tech")
    row, = response.context["rows"]
    assert row["did"] == did("bridge")
    assert [p["circles"] for p in row["sources"][:2]] == [
        [{"slug": "design", "name": "Design"}],
        [{"slug": "civic-tech", "name": "Civic tech"}],
    ]
    assert "Retired tag" not in response.text
    assert {r["did"] for r in suggestions(client, circle="design").context["rows"]} == {
        did("bridge"), did("clique"), did("lopsided"), did("review"),
    }
    assert suggestions(client, circle="retired-tag").context["rows"] == []


async def test_direct_replies_can_surface_a_nonfollower_but_one_way_signals_cannot(db, client):
    await add_profiles(db, "sourceone", "sourcetwo", "a_shared", "z_direct", "bystander", "stale")
    await db.upsert_actor(verified(did("a_shared"), followersCount=500_000))
    await following(db, "sourceone", "sourcetwo")
    await known_paths(db, "a_shared", "sourceone", "sourcetwo")
    for name in ("z_direct", "bystander", "stale"):
        now = datetime.now(timezone.utc) - timedelta(days=200 if name == "stale" else 1)
        root = f"at://did:plc:me/app.bsky.feed.post/{name}"
        reply = f"at://{did(name)}/app.bsky.feed.post/reply"
        await db.record_interactions([
            {"did": did(name), "direction": "inbound", "kind": "reply", "uri": reply,
             "subject": root, "thread": root, "occurred_at": now.isoformat()},
            {"did": did(name), "direction": "outbound", "kind": "reply", "uri": root + "-reply",
             "subject": root if name == "bystander" else reply, "thread": root,
             "occurred_at": (now + timedelta(minutes=1)).isoformat()},
            {"did": did(name), "direction": "inbound", "kind": "quote", "uri": reply + "-quote",
             "subject": root, "thread": root, "occurred_at": now.isoformat()},
        ])

    response = suggestions(client)
    assert [r["did"] for r in response.context["rows"]] == [did("z_direct"), did("a_shared")]
    assert response.context["rows"][0]["reciprocal_threads"] == 1
    assert f'action="/followers/{did("z_direct")}/follow"' not in response.text
    sorted_response = suggestions(client, order="shared")
    assert [r["did"] for r in sorted_response.context["rows"]] == [did("a_shared"), did("z_direct")]


async def test_candidate_and_source_visibility_are_enforced_before_eligibility(db, client, monkeypatch):
    from sonde.web import follow_suggestions

    monkeypatch.setenv("BLUESKY_ACTOR", "operatordefault.bsky.social")
    monkeypatch.setattr(follow_suggestions, "settings", replace(settings, respect_no_unauthenticated=True))
    await add_profiles(db, "publicone", "publictwo", "hiddensource", "privatesource", "public",
                       "overlap", "secret", "missing", "invalid", "already", "self", "operatordefault",
                       followers=("hiddensource", "secret"))
    await db.upsert_actor(actor(did("privatesource"), labels=[{"val": "!no-unauthenticated"}]))
    await db.upsert_actor(actor(did("privatecandidate"), labels=[{"val": "!no-unauthenticated"}]))
    await db.upsert_actor(actor(did("invalid"), handle="handle.invalid"))
    await db.mark_unservable([did("missing")])
    await db.set_ignored(did("hiddensource"), True)
    await db.set_ignored(did("secret"), True)
    await db.set_meta("subject_did", did("self"))
    await following(db, "publicone", "publictwo", "hiddensource", "privatesource", "already")
    for name in ("public", "secret", "privatecandidate", "missing", "invalid", "already", "self",
                 "operatordefault", "unresolved"):
        await known_paths(db, name, "publicone", "publictwo")
    await known_paths(db, "overlap", "publicone", "hiddensource", "privatesource")

    response = suggestions(client)
    assert [r["did"] for r in response.context["rows"]] == [did("public")]
    assert response.context["coverage"]["followed_sources"] == 3
    for name in ("hiddensource", "privatesource", "secret", "privatecandidate", "missing", "invalid",
                 "already", "self", "operatordefault", "unresolved", "overlap"):
        assert did(name) not in response.text


async def test_empty_graph_abstains(db, client):
    await add_profiles(db, "highprofile", followers=("highprofile",))

    response = suggestions(client)
    assert response.context["rows"] == []
    assert "No suggestions yet" in response.text


async def test_filtered_pages_keep_a_stable_order_without_popularity_boosts(db, client):
    names = [f"profile{i:02}" for i in range(27)]
    await add_profiles(db, "circleone", "circletwo", *names)
    await db.upsert_actor(verified(did("profile26"), followersCount=1_000_000))
    await following(db, "circleone", "circletwo")
    await db.create_group("First")
    await db.create_group("Second")
    await db.tag_actor("first", did("circleone"))
    await db.tag_actor("second", did("circletwo"))
    for name in reversed(names):
        await known_paths(db, name, "circleone", "circletwo")

    first = suggestions(client, circle="first", crossover="second", order="shared")
    assert first.context["total"] == 27
    assert [r["did"] for r in first.context["rows"]] == [did(name) for name in names[:25]]
    assert "?circle=first&amp;crossover=second&amp;order=shared&amp;page=2" in first.text
    second = suggestions(client, circle="first", crossover="second", order="shared", page=2)
    assert [r["did"] for r in second.context["rows"]] == [did("profile25"), did("profile26")]


async def test_many_shared_connections_outrank_a_reply_only_candidate(db, client):
    sources = [f"shared{i:02}" for i in range(20)]
    await add_profiles(db, "stronggraph", "onlyreply", *sources)
    await following(db, *sources)
    await known_paths(db, "stronggraph", *sources)
    root = "at://did:plc:operator/app.bsky.feed.post/root"
    inbound_uri = "at://did:plc:onlyreply/app.bsky.feed.post/inbound"
    outbound_uri = "at://did:plc:operator/app.bsky.feed.post/outbound"
    now = datetime.now(timezone.utc)
    await db.record_interactions([
        {"did": did("onlyreply"), "direction": "inbound", "kind": "reply", "uri": inbound_uri,
         "subject": root, "thread": root, "occurred_at": (now - timedelta(minutes=1)).isoformat()},
        {"did": did("onlyreply"), "direction": "outbound", "kind": "reply", "uri": outbound_uri,
         "subject": inbound_uri, "thread": root, "occurred_at": now.isoformat()},
    ])

    assert [row["did"] for row in suggestions(client).context["rows"]] == [
        did("stronggraph"), did("onlyreply"),
    ]
