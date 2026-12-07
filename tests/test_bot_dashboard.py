from datetime import datetime, timedelta, timezone
from html import unescape
import re

import pytest
from httpx import ASGITransport, AsyncClient

from sonde.bot_accounts import BotAccount
from sonde.db import bot_analytics
from sonde.web.app import create_app

ALPHA = "did:plc:alpha"
BETA = "did:plc:beta"
ACTOR = "did:plc:actor"
OTHER = "did:plc:other"
FALL_DAY = "2024-11-03"


def moment(value):
    return datetime.fromisoformat(value)


def post_uri(did, rkey):
    return f"at://{did}/app.bsky.feed.post/{rkey}"


def interaction(kind, rkey, when, *, actor=ACTOR, subject=None):
    collection = kind if kind in {"like", "repost"} else "post"
    return {"kind": kind, "uri": f"at://{actor}/app.bsky.feed.{collection}/{rkey}",
            "actor_did": actor, "subject_uri": subject, "occurred_at": when}


def published(kind, rkey, text, when):
    return {"kind": kind, "uri": post_uri(ALPHA, rkey), "text": text, "published_at": when}


def captured_events(response):
    assert response.status_code == 200
    assert 'id="captured-events"' in response.text
    return response.text.split('id="captured-events"', 1)[1].split("</section>", 1)[0]


@pytest.fixture
async def client(db):
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as ac:
        yield ac


async def enroll(did=ALPHA, label="Alpha"):
    await bot_analytics.ensure_account(
        BotAccount(did, label, "SONDE_BOT_TEST_APP_PASSWORD"), moment("2024-11-01T07:00:00Z"),
    )


async def test_bot_portfolio_renders_before_enrollment(client):
    response = await client.get("/bots")

    assert response.status_code == 200
    assert "No bot accounts enrolled" in response.text


async def test_bot_reports_is_a_primary_link_and_stays_current_on_bot_detail(client):
    await enroll()
    for path, active in [("/followers", False), ("/bots", True), (f"/bots/{ALPHA}", True)]:
        response = await client.get(path)
        assert response.status_code == 200
        nav = response.text.split("</nav>", 1)[0]
        links = re.findall(r'<a href="/bots"([^>]*)>Bot reports</a>', nav)
        assert len(links) == 2  # One visible shortcut at each breakpoint.
        assert all(('aria-current="page"' in link) is active for link in links)


async def test_bot_portfolio_compares_each_recipient(client):
    await enroll()
    await enroll(BETA, "Beta")
    now = datetime.now(timezone.utc)
    prior = (now - timedelta(minutes=2)).isoformat()
    published_at = now - timedelta(days=3)
    with_response = published("original", "first", "Post with a response", published_at)
    without_response = published("original", "second", "Post without responses", published_at)
    await bot_analytics.save_collection(ALPHA, "posts", [with_response, without_response])
    cross_bot = interaction("mention", "both-bots", prior, actor=OTHER)
    await bot_analytics.save_collection(ALPHA, "interactions", [
        interaction("like", "one", prior),
        interaction("quote", "two", published_at + timedelta(hours=6), subject=with_response["uri"]),
        cross_bot,
    ], starts_at=published_at, ends_at=now)
    await bot_analytics.save_collection(BETA, "interactions", [cross_bot])
    await bot_analytics.finish_collection(BETA, now, error="Notifications unavailable")

    response = await client.get("/bots")

    assert response.status_code == 200
    alpha, beta = response.text.split("<article")[1:]
    assert f'href="/bots/{ALPHA}">Alpha</a>' in alpha
    assert f'href="/bots/{BETA}">Beta</a>' in beta
    for card, interactions, people in [(alpha, 3, 2), (beta, 1, 1)]:
        assert re.search(rf"Captured interactions</dt>\s*<dd[^>]*>{interactions}</dd>", card)
        assert re.search(rf"Distinct actors</dt>\s*<dd[^>]*>{people}</dd>", card)
    assert re.search(r"Median responses per post</dt>\s*<dd[^>]*>0.5</dd>", alpha)
    assert "First 24 hours, 2 covered windows" in alpha
    assert re.search(r"Median responses per post</dt>\s*<dd[^>]*>—</dd>", beta)
    assert "Collection issue" in beta
    assert "Notifications unavailable" in beta


async def test_day_and_kind_filter_follow_pacific_midnight_on_25_hour_day(client):
    await enroll()
    await enroll(BETA, "Beta")
    subject = post_uri(ALPHA, "target")
    await bot_analytics.save_collection(ALPHA, "interactions", [
        interaction("reply", "before-pacific-midnight", "2024-11-03T06:59:59Z", subject=subject),
        interaction("reply", "at-pacific-midnight", "2024-11-03T07:00:00Z", subject=subject),
        interaction("like", "different-kind", "2024-11-03T09:00:00Z", subject=subject),
        interaction("reply", "last-second-of-fall-day", "2024-11-04T07:59:59Z", subject=subject),
        interaction("reply", "after-pacific-midnight", "2024-11-04T08:00:00Z", subject=subject),
    ])
    await bot_analytics.save_collection(BETA, "interactions", [
        interaction("reply", "other-bot-reply", "2024-11-03T09:00:00Z"),
    ])

    response = await client.get(f"/bots/{ALPHA}", params={"day": FALL_DAY, "kind": "reply"})
    events = captured_events(response)

    assert f"https://bsky.app/profile/{ACTOR}/post/at-pacific-midnight" in events
    assert f"https://bsky.app/profile/{ACTOR}/post/last-second-of-fall-day" in events
    assert "before-pacific-midnight" not in events
    assert "after-pacific-midnight" not in events
    assert "other-bot-reply" not in events
    assert "Liked" not in events
    assert "2 found" in events


async def test_daily_coverage_shows_short_day_and_gaps_separately_for_each_stream(client):
    await enroll()
    await bot_analytics.save_collection(
        ALPHA, "interactions", [], starts_at=moment("2024-03-09T08:00:00Z"),
        ends_at=moment("2024-03-10T04:00:00Z"),
    )
    await bot_analytics.save_collection(
        ALPHA, "interactions", [], starts_at=moment("2024-03-10T08:00:00Z"),
        ends_at=moment("2024-03-11T07:00:00Z"),
    )
    await bot_analytics.save_collection(
        ALPHA, "posts", [], starts_at=moment("2024-03-10T12:00:00Z"),
        ends_at=moment("2024-03-11T07:00:00Z"),
    )

    response = await client.get(f"/bots/{ALPHA}", params={"day": "2024-03-10"})

    assert response.status_code == 200
    table = response.text.split("<table data-sort-table", 1)[1].split("</table>", 1)[0]
    days = {
        re.search(r'<time datetime="([^"]+)', row).group(1): row
        for row in table.split("</tr>") if "<time datetime=" in row
    }
    assert list(days) == sorted(days, reverse=True)
    assert 'data-sort-type="date" aria-sort="descending"' in table
    assert re.findall(r'title="2024-03-10 · (\w+)"', days["2024-03-10"]) == ["Covered", "Partial"]
    assert re.findall(r'title="2024-03-09 · (\w+)"', days["2024-03-09"]) == ["Partial", "Unknown"]
    assert re.findall(r'title="2024-03-08 · (\w+)"', days["2024-03-08"]) == ["Unknown", "Unknown"]
    assert "2024-03-09 00:00 PST" in response.text


async def test_first_24h_median_includes_zero_and_excludes_gap_and_late_response(client):
    await enroll()
    zero = published("original", "zero", "An original with no responses", "2024-11-01T08:00:00Z")
    two = published("quote", "two", "A quote with two early responses", "2024-11-01T12:00:00Z")
    gap = published("reply", "gap", "A reply during a coverage gap", "2024-11-02T13:00:00Z")
    await bot_analytics.save_collection(ALPHA, "posts", [zero, two, gap])
    # The 2nd span touches the 1st. The gap after it invalidates the reply.
    for start, end in [
        ("2024-11-01T07:00:00Z", "2024-11-01T16:00:00Z"),
        ("2024-11-01T16:00:00Z", "2024-11-02T14:00:00Z"),
        ("2024-11-03T07:00:00Z", "2024-11-04T08:00:00Z"),
    ]:
        await bot_analytics.save_collection(
            ALPHA, "interactions", [], starts_at=moment(start), ends_at=moment(end),
        )
    await bot_analytics.save_collection(ALPHA, "interactions", [
        interaction("like", "first", "2024-11-01T12:00:00Z", subject=two["uri"]),
        interaction("reply", "second", "2024-11-02T11:59:59Z", subject=two["uri"]),
        interaction("quote", "at-24h", "2024-11-02T12:00:00Z", subject=two["uri"]),
        interaction("mention", "standalone", "2024-11-01T13:00:00Z"),
        interaction("reply", "during-gap", "2024-11-02T14:00:00Z", subject=gap["uri"]),
    ])

    response = await client.get(f"/bots/{ALPHA}", params={"day": "2024-11-01"})

    assert response.status_code == 200
    assert re.search(r"Median responses per post</dt>\s*<dd[^>]*>1</dd>", response.text)
    assert "2 covered windows" in response.text
    assert "A quote with two early responses" in response.text
    assert "An original with no responses" in response.text
    assert "at-24h" not in captured_events(response)

    selected = await client.get(
        f"/bots/{ALPHA}", params={"day": FALL_DAY, "post_kind": "original"},
    )
    assert re.search(r"Median responses per post</dt>\s*<dd[^>]*>0</dd>", selected.text)
    assert "1 covered window" in selected.text

    post = await client.get(f"/bots/{ALPHA}", params={"post": two["uri"]})
    assert "A quote with two early responses" in captured_events(post)
    assert f"https://bsky.app/profile/{ACTOR}/post/at-24h" in captured_events(post)
    assert "standalone" not in captured_events(post)
    assert "during-gap" not in captured_events(post)

    post_on_day = await client.get(f"/bots/{ALPHA}", params={"day": "2024-11-01", "post": two["uri"]})
    drilldown = re.search(r'<a href="([^"]+)"\s+[^>]*aria-label="View captured mentions"', post_on_day.text)
    assert drilldown
    mentions = await client.get(unescape(drilldown[1]))
    assert mentions.status_code == 200
    assert "standalone" in captured_events(mentions)


async def test_recent_post_without_completed_24h_cannot_enter_median(client):
    await enroll()
    now = datetime.now(timezone.utc)
    recent = published("original", "new", "A post that is too recent", now - timedelta(minutes=2))
    await bot_analytics.save_collection(ALPHA, "posts", [recent])
    # Guard the elapsed-time rule even if coverage is unexpectedly future-dated.
    await bot_analytics.save_collection(
        ALPHA, "interactions", [], starts_at=now - timedelta(days=2), ends_at=now + timedelta(days=2),
    )

    response = await client.get(f"/bots/{ALPHA}")

    assert response.status_code == 200
    assert "A post that is too recent" in response.text
    assert re.search(r"Median responses per post</dt>\s*<dd[^>]*>—</dd>", response.text)
    assert "0 covered windows" in response.text


async def test_filters_preserve_existing_drilldown_on_page_links(client):
    await enroll()
    await enroll(BETA, "Beta")
    original = published("original", "original", "Original post body", "2024-11-03T07:00:00Z")
    quote = published("quote", "quoted", "Quote post body", "2024-11-03T08:00:00Z")
    reply = published("reply", "published-reply", "Reply post body", "2024-11-03T08:00:01Z")
    await bot_analytics.save_collection(ALPHA, "posts", [original, quote, reply])
    await bot_analytics.save_collection(ALPHA, "interactions", [
        interaction("reply", f"reply-{n:02}", f"2024-11-03T09:00:{n:02}Z", subject=quote["uri"])
        for n in range(26)
    ])
    await bot_analytics.save_collection(ALPHA, "interactions", [
        interaction("reply", "reply-to-original", "2024-11-03T09:00:00Z", subject=original["uri"]),
        interaction("quote", "quote-of-quote", "2024-11-03T09:00:00Z", subject=quote["uri"]),
    ])
    response = await client.get(f"/bots/{ALPHA}", params={
        "day": FALL_DAY, "kind": "reply", "post_kind": "quote", "post": quote["uri"],
    })
    events = captured_events(response)
    assert "26 found" in events
    assert "/post/reply-00" not in events
    assert "/post/reply-25" in events
    assert f"https://bsky.app/profile/{ALPHA}/post/quoted" in response.text
    assert "Original post body" not in response.text
    assert "Reply post body" not in response.text

    next_page = re.search(r'href="([^"]+)" rel="next"', events)
    assert next_page
    following = captured_events(await client.get(unescape(next_page[1])))
    assert "/post/reply-00" in following
    assert "/post/reply-25" not in following
    assert "reply-to-original" not in following
    assert "quote-of-quote" not in following
    assert (await client.get(f"/bots/{BETA}", params={"post": quote["uri"]})).status_code == 404


async def test_portfolio_shows_pending_roster_entries_and_safe_configuration_errors(client, monkeypatch):
    monkeypatch.setenv("SONDE_BOT_ACCOUNTS", """[
        {"did": "did:plc:pending", "label": "Pending bot", "password_env": "SONDE_BOT_PENDING_APP_PASSWORD"},
        {"did": "invalid", "label": "Invalid configuration", "password_env": "unexpected-secret"}
    ]""")

    response = await client.get("/bots")

    assert response.status_code == 200
    assert "Pending bot" in response.text
    assert "Awaiting first collection" in response.text
    assert "Invalid bot account entry 2 in SONDE_BOT_ACCOUNTS." in response.text
    assert "unexpected-secret" not in response.text
    assert "SONDE_BOT_PENDING_APP_PASSWORD" not in response.text
