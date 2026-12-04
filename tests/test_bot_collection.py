from datetime import datetime, timedelta, timezone
import json

import httpx
import pytest


PIPE = "did:plc:aaaaaaaaaaaaaaaaaaaaaaaa"
FLEET = "did:plc:bbbbbbbbbbbbbbbbbbbbbbbb"
READER = "did:plc:cccccccccccccccccccccccc"
NOW = datetime(2026, 12, 3, 20, tzinfo=timezone.utc)
BEGIN = datetime(2026, 1, 1, tzinfo=timezone.utc)
POST = f"at://{READER}/app.bsky.feed.post/shared"
PIPE_POST = f"at://{PIPE}/app.bsky.feed.post/thread"


@pytest.fixture(autouse=True)
def fast_requests(monkeypatch):
    from sonde.api import client

    monkeypatch.setattr(client, "_shared", client.RateLimiter(10_000))


def session(did):
    name = did.split(":")[-1]
    return {"did": did, "handle": f"{name}.example", "accessJwt": f"access-{name}",
            "refreshJwt": f"refresh-{name}"}


def note(reason, *, suffix="shared", when="2026-12-02T19:00:00Z", **attributes):
    collection = {"like": "like", "repost": "repost"}.get(reason, "post")
    return {"uri": f"at://{READER}/app.bsky.feed.{collection}/{suffix}",
            "cid": "content-id", "author": {"did": READER, "handle": "reader.example"},
            "reason": reason, "indexedAt": when, "isRead": False,
            "record": {}, **attributes}


def enroll(monkeypatch, *dids):
    from sonde import bot_accounts

    accounts = []
    for index, did in enumerate(dids):
        password_env = f"TEST_BOT_PASSWORD_{index}"
        monkeypatch.setenv(password_env, f"dedicated-{index}")
        accounts.append(bot_accounts.BotAccount(
            did=did, label=f"Bot {index}", password_env=password_env,
            pds=f"https://bot-{index}.example",
        ))
    monkeypatch.setattr(bot_accounts, "configured_accounts", lambda: (accounts, []))
    return accounts


def feed_item(did, key, *, indexed_at="2026-12-02T17:00:00Z", reason=None, **context):
    post = {"uri": f"at://{did}/app.bsky.feed.post/{key}", "cid": "content-id",
            "author": {"did": did, "handle": "writer.example"}, "indexedAt": indexed_at,
            "record": {"$type": "app.bsky.feed.post", "text": f"Text for {key}", **context}}
    item = {"post": post}
    if reason is not None:
        item["reason"] = reason
    return item


def single_bot_io(*, notifications=None, feed=None):
    def respond(request):
        method = request.url.path.rsplit("/", 1)[-1]
        assert request.url.host == "bot-0.example"
        if method == "com.atproto.server.createSession":
            assert request.method == "POST"
            assert json.loads(request.content)["identifier"] == PIPE
            return httpx.Response(200, json=session(PIPE))
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer " + session(PIPE)["accessJwt"]
        if method == "app.bsky.notification.listNotifications":
            return notifications(request) if callable(notifications) else httpx.Response(
                200, json={"notifications": notifications or []},
            )
        if method == "app.bsky.feed.getAuthorFeed":
            return feed(request) if callable(feed) else httpx.Response(200, json={"feed": feed or []})
        if method == "app.bsky.actor.getProfiles":
            return httpx.Response(200, json={"profiles": []})
        raise AssertionError(method)

    return httpx.MockTransport(respond)


async def test_shared_mention_survives_replay_once_per_recipient(db, monkeypatch):
    from sonde.sync import bot_analytics
    from sonde.db import bot_analytics as reports

    accounts = enroll(monkeypatch, PIPE, FLEET)
    login_dids = []

    def respond(request):
        method = request.url.path.rsplit("/", 1)[-1]
        account = {"bot-0.example": accounts[0], "bot-1.example": accounts[1]}[
            request.url.host]
        if method == "com.atproto.server.createSession":
            assert request.method == "POST"
            assert json.loads(request.content) == {
                "identifier": account.did, "password": account.password,
            }
            assert "Authorization" not in request.headers
            login_dids.append(account.did)
            return httpx.Response(200, json=session(account.did))
        assert request.method == "GET"
        if method == "app.bsky.notification.listNotifications":
            assert request.headers["Authorization"] == "Bearer " + session(account.did)["accessJwt"]
            if "cursor" not in request.url.params:
                return httpx.Response(200, json={"notifications": [], "cursor": "next"})
            assert request.url.params["cursor"] == "next"
            return httpx.Response(200, json={"notifications": [note("mention")]})
        if method == "app.bsky.feed.getAuthorFeed":
            assert request.url.params["actor"] == account.did
            return httpx.Response(200, json={"feed": []})
        if method == "app.bsky.actor.getProfiles":
            return httpx.Response(200, json={"profiles": []})
        raise AssertionError(method)

    transport = httpx.MockTransport(respond)
    await bot_analytics.collect(transport=transport, now=NOW)
    await bot_analytics.collect(transport=transport, now=NOW)

    for did in (PIPE, FLEET):
        events = await reports.activity(did, BEGIN, NOW)
        assert [(row["uri"], row["kind"], row["subject_uri"]) for row in events] == [
            (POST, "mention", None),
        ]
    assert login_dids == [PIPE, FLEET]


async def test_only_direct_responses_are_attributed_to_a_bot_post(db, monkeypatch):
    from sonde.db import bot_analytics as reports
    from sonde.sync import bot_analytics

    enroll(monkeypatch, PIPE)
    records = [
        note("like", suffix="like", reasonSubject=PIPE_POST),
        note("repost", suffix="repost", reasonSubject=PIPE_POST),
        note("quote", suffix="quote", reasonSubject=PIPE_POST),
        note("reply", suffix="direct", record={"reply": {"parent": {"uri": PIPE_POST}}}),
        note("reply", suffix="indirect", reasonSubject=PIPE_POST,
             record={"reply": {"root": {"uri": PIPE_POST}, "parent": {"uri": POST}}}),
        note("reply", suffix="unknown-parent", reasonSubject=PIPE_POST),
        note("mention", suffix="mention", reasonSubject=PIPE_POST),
        note("follow", suffix="follow"),
    ]

    await bot_analytics.collect(transport=single_bot_io(notifications=records), now=NOW)

    rows = await reports.activity(PIPE, BEGIN, NOW)
    assert {row["uri"].rsplit("/", 1)[-1]: (row["kind"], row["subject_uri"]) for row in rows} == {
        "like": ("like", PIPE_POST), "repost": ("repost", PIPE_POST), "quote": ("quote", PIPE_POST),
        "direct": ("reply", PIPE_POST), "indirect": ("reply", None),
        "unknown-parent": ("reply", None), "mention": ("mention", None),
    }


async def test_author_feed_retains_bot_posts_and_handles_post_timestamps(db, monkeypatch):
    from sonde.db import bot_analytics as reports
    from sonde.sync import bot_analytics

    enroll(monkeypatch, PIPE)
    feed = [
        feed_item(PIPE, "original", createdAt="2026-01-02T09:00:00-08:00"),
        feed_item(PIPE, "quote", createdAt="2099-01-01T18:00:00Z",
                  embed={"$type": "app.bsky.embed.recordWithMedia",
                         "record": {"record": {"uri": POST}}}),
        feed_item(PIPE, "reply", createdAt="bad", reply={"parent": {"uri": POST}}),
        feed_item(PIPE, "pinned", reason={"$type": "app.bsky.feed.defs#reasonPin"}),
        feed_item(PIPE, "self-repost", reason={"$type": "app.bsky.feed.defs#reasonRepost"}),
        feed_item(READER, "foreign"),
    ]

    await bot_analytics.collect(transport=single_bot_io(feed=feed), now=NOW)

    rows = await reports.posts(PIPE, BEGIN, NOW)
    assert [(row["kind"], row["text"], datetime.fromisoformat(row["published_at"])) for row in rows] == [
        ("original", "Text for original", datetime(2026, 1, 2, 17, tzinfo=timezone.utc)),
        ("quote", "Text for quote", datetime(2026, 12, 2, 17, tzinfo=timezone.utc)),
        ("reply", "Text for reply", datetime(2026, 12, 2, 17, tzinfo=timezone.utc)),
    ]


async def test_invalid_optional_profile_fields_do_not_discard_events_or_posts(db, monkeypatch):
    from sonde.db import bot_analytics as reports
    from sonde.sync import bot_analytics

    enroll(monkeypatch, PIPE)
    notification = note("mention", author={
        "did": READER, "handle": "reader.example", "labels": ["invalid", {"val": "bot"}],
        "displayName": {"unexpected": "object"}, "verification": "invalid",
    })

    result = await bot_analytics.collect(
        transport=single_bot_io(notifications=[notification], feed=[feed_item(PIPE, "own")]),
        now=NOW,
    )

    assert result["failed"] == 0
    assert [(row["actor_did"], row["handle"]) for row in await reports.activity(PIPE, BEGIN, NOW)] == [
        (READER, "reader.example"),
    ]
    assert [row["text"] for row in await reports.posts(PIPE, BEGIN, NOW)] == ["Text for own"]


@pytest.mark.parametrize("failure", ["cap", "http", "malformed"])
async def test_incomplete_stream_retains_rows_and_exposes_gaps(db, monkeypatch, failure):
    from sonde.db import bot_analytics as reports
    from sonde.sync import bot_analytics

    enroll(monkeypatch, PIPE)
    initial = NOW - timedelta(days=2)
    old = note("mention", suffix="old", when="2026-12-01T19:00:00Z")
    new = note("mention", suffix="new")
    stage = "initial"

    def notifications(request):
        cursor = request.url.params.get("cursor")
        if stage == "initial":
            return httpx.Response(200, json={"notifications": [old]})
        if cursor is None:
            return httpx.Response(200, json={"notifications": [new], "cursor": "more"})
        assert cursor == "more"
        if stage == "incomplete":
            if failure == "http":
                return httpx.Response(403, json={"message": "opaque remote detail"})
            assert failure == "malformed"
            return httpx.Response(200, json={"notifications": [note("mention", when="malformed")]})
        return httpx.Response(200, json={"notifications": [old]})

    transport = single_bot_io(notifications=notifications)
    await bot_analytics.collect(transport=transport, now=initial)
    stage = "incomplete"
    result = await bot_analytics.collect(
        transport=transport, now=NOW, max_pages=1 if failure == "cap" else 2,
    )
    assert result["failed"] == 1
    rows = await reports.activity(PIPE, BEGIN, NOW)
    assert [row["uri"].rsplit("/", 1)[-1] for row in rows] == ["old", "new"]

    spans = await reports.coverage(PIPE)
    inbound = [row for row in spans if row["stream"] == "interactions"]
    if failure == "cap":
        assert [datetime.fromisoformat(row["ends_at"]) for row in inbound] == [initial, NOW]
        assert datetime.fromisoformat(inbound[1]["starts_at"]) == datetime(
            2026, 12, 2, 19, microsecond=1, tzinfo=timezone.utc,
        )
    else:
        assert [datetime.fromisoformat(row["ends_at"]) for row in inbound] == [initial]
    assert any(row["stream"] == "posts" and datetime.fromisoformat(row["ends_at"]) == NOW
               for row in spans)

    stage = "recovered"
    next_run = NOW + timedelta(minutes=15)
    await bot_analytics.collect(transport=transport, now=next_run)
    spans = await reports.coverage(PIPE)
    inbound = [row for row in spans if row["stream"] == "interactions"]
    expected_ends = [initial, next_run] if failure == "cap" else [next_run]
    assert [datetime.fromisoformat(row["ends_at"]) for row in inbound] == expected_ends
    assert len(await reports.activity(PIPE, BEGIN, next_run)) == 2


async def test_wrong_did_and_redirect_leave_other_streams_isolated(db, monkeypatch, caplog):
    from sonde.api.auth import authenticator
    from sonde.db import bot_analytics as reports
    from sonde.sync import bot_analytics

    enroll(monkeypatch, PIPE, FLEET)
    requests = []
    personal_tokens = []

    async def personal_token():
        personal_tokens.append(True)
        return "personal-secret"

    monkeypatch.setattr(authenticator, "token", personal_token)

    def respond(request):
        method = request.url.path.rsplit("/", 1)[-1]
        requests.append((request.url.host, method))
        if method == "com.atproto.server.createSession":
            return httpx.Response(200, json=session(FLEET))
        if method == "app.bsky.notification.listNotifications":
            assert request.headers["Authorization"] == "Bearer " + session(FLEET)["accessJwt"]
            return httpx.Response(307, headers={"Location": "https://untrusted.example/note"},
                                  json={"message": "remote-secret"})
        if method == "app.bsky.feed.getAuthorFeed":
            return httpx.Response(200, json={"feed": []})
        raise AssertionError(method)

    result = await bot_analytics.collect(transport=httpx.MockTransport(respond), now=NOW)

    assert personal_tokens == []
    assert requests == [
        ("bot-0.example", "com.atproto.server.createSession"),
        ("bot-1.example", "com.atproto.server.createSession"),
        ("bot-1.example", "app.bsky.notification.listNotifications"),
        ("bot-1.example", "app.bsky.feed.getAuthorFeed"),
    ]
    accounts = {row["did"]: row for row in await reports.accounts()}
    assert result["failed"] == 2
    assert "DID" in accounts[PIPE]["last_error"]
    assert "307" in accounts[FLEET]["last_error"]
    assert await reports.coverage(PIPE) == []
    assert [row["stream"] for row in await reports.coverage(FLEET)] == ["posts"]
    for secret in ("dedicated-0", "dedicated-1", "personal-secret", "remote-secret", session(FLEET)["accessJwt"]):
        assert secret not in repr((result, accounts)) + caplog.text


async def test_removed_account_is_paused_when_another_entry_is_invalid(db, monkeypatch):
    from sonde import bot_accounts
    from sonde.db import bot_analytics as reports
    from sonde.sync import bot_analytics

    pipe, fleet = enroll(monkeypatch, PIPE, FLEET)
    roster, issues = [pipe], []
    monkeypatch.setattr(bot_accounts, "configured_accounts", lambda: (roster, issues))
    logins = []
    transport = single_bot_io(notifications=[note("mention")])

    def observe(request):
        if request.method == "POST":
            logins.append(request.url.host)
        return transport.handler(request)

    observed = httpx.MockTransport(observe)
    await bot_analytics.collect(transport=observed, now=NOW)

    roster[:] = [fleet]
    issues.append("Invalid bot account entry 2 in SONDE_BOT_ACCOUNTS.")
    monkeypatch.delenv(fleet.password_env)
    await bot_analytics.collect(transport=observed, now=NOW + timedelta(minutes=15))

    accounts = {row["did"]: row for row in await reports.accounts()}
    assert accounts[PIPE]["active"] == 0
    assert accounts[FLEET]["active"] == 1
    assert len(await reports.activity(PIPE, BEGIN, NOW)) == 1

    roster[:] = [pipe, fleet]
    issues.clear()
    await bot_analytics.collect(transport=observed, now=NOW + timedelta(minutes=30))
    assert logins == ["bot-0.example", "bot-0.example"]


async def test_dedicated_read_client_rejects_bluesky_record_writes(monkeypatch):
    from sonde.api.auth import Authenticator, authenticator
    from sonde.api.client import BlueskyClient

    async def personal_token():
        return "personal-secret"

    monkeypatch.setattr(authenticator, "token", personal_token)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"uri": PIPE_POST}))
    async with BlueskyClient(read_auth=Authenticator(), transport=transport) as client:
        with pytest.raises(PermissionError):
            await client.xrpc_post("com.atproto.repo.createRecord", {})
