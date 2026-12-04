from datetime import date, datetime, timedelta, timezone
from dataclasses import replace

import pytest

from sonde.bot_accounts import BotAccount, configured_accounts, covers, day_bounds
from sonde.db import bot_analytics


NOW = datetime(2026, 12, 3, 22, tzinfo=timezone.utc)
FIRST = BotAccount("did:plc:first", "First", "SONDE_BOT_FIRST_APP_PASSWORD")
SECOND = BotAccount("did:plc:second", "Second", "SONDE_BOT_SECOND_APP_PASSWORD")


def test_dedicated_password_is_separate_from_enrollment(monkeypatch):
    monkeypatch.setenv("SONDE_BOT_ACCOUNTS", """[
        {"did":"did:plc:first","label":"First","password_env":"SONDE_BOT_FIRST_APP_PASSWORD"},
        {"did":"did:plc:other","label":"Other","password_env":"SMTP_PASSWORD"}
    ]""")
    monkeypatch.setenv(FIRST.password_env, "private-test-value")
    accounts, issues = configured_accounts()
    assert accounts == [FIRST]
    assert accounts[0].password == "private-test-value"
    assert len(issues) == 1
    assert "private-test-value" not in repr(accounts)


@pytest.mark.parametrize(("day", "hours"), [(date(2026, 3, 8), 23), (date(2026, 11, 1), 25)])
def test_pacific_day_bounds_follow_daylight_saving(day, hours):
    start, end = day_bounds(day)
    assert end - start == timedelta(hours=hours)


async def test_same_mention_for_two_recipients_survives_replay(db):
    row = {"uri": "at://did:plc:person/app.bsky.feed.post/mention", "kind": "mention",
           "actor_did": "did:plc:person", "subject_uri": None, "occurred_at": NOW}
    for account in (FIRST, SECOND, FIRST):
        await bot_analytics.ensure_account(account, NOW)
        await bot_analytics.save_collection(
            account.did, "interactions", [row],
            actors=[{"did": row["actor_did"], "handle": "reader.example"}],
        )
    for account in (FIRST, SECOND):
        events = await bot_analytics.activity(account.did, NOW, NOW + timedelta(hours=1))
        assert [(event["uri"], event["handle"]) for event in events] == [
            (row["uri"], "reader.example"),
        ]


async def test_gap_between_coverage_spans_remains_visible_until_filled(db):
    await bot_analytics.ensure_account(FIRST, NOW)
    later = NOW + timedelta(hours=3)
    for lower, upper in ((0, 1), (2, 3)):
        await bot_analytics.save_collection(
            FIRST.did, "interactions", [],
            starts_at=NOW + timedelta(hours=lower), ends_at=NOW + timedelta(hours=upper),
        )
    assert not covers(await bot_analytics.coverage(FIRST.did), "interactions", NOW, later)
    await bot_analytics.save_collection(
        FIRST.did, "interactions", [],
        starts_at=NOW + timedelta(hours=1), ends_at=NOW + timedelta(hours=2),
    )
    assert covers(await bot_analytics.coverage(FIRST.did), "interactions", NOW, later)


async def test_unenrolling_preserves_prior_posts_and_identity(db):
    await bot_analytics.sync_accounts([FIRST], NOW)
    post = {"uri": "at://did:plc:first/app.bsky.feed.post/p", "kind": "original",
            "text": "Hi", "published_at": NOW}
    await bot_analytics.save_collection(FIRST.did, "posts", [post])
    await bot_analytics.finish_collection(FIRST.did, NOW, handle="updated.example")
    await bot_analytics.sync_accounts([SECOND], NOW + timedelta(days=1))
    by_did = {row["did"]: row for row in await bot_analytics.accounts()}
    assert by_did[FIRST.did]["active"] == 0
    assert by_did[FIRST.did]["handle"] == "updated.example"
    assert (await bot_analytics.post(FIRST.did, post["uri"]))["text"] == "Hi"


async def test_visibility_controls_apply_to_activity_and_enrichment_keeps_counts(db, monkeypatch):
    from sonde.config import settings

    await bot_analytics.ensure_account(FIRST, NOW)
    base = {"kind": "like", "subject_uri": None, "occurred_at": NOW}
    await bot_analytics.save_collection(FIRST.did, "interactions", [
        {**base, "uri": "like:visible", "actor_did": "did:plc:visible"},
        {**base, "uri": "like:private", "actor_did": "did:plc:private"},
    ], actors=[
        {"did": "did:plc:visible", "followersCount": 12345},
        {"did": "did:plc:private", "labels": [{"val": "!no-unauthenticated"}]},
    ])
    await bot_analytics.save_collection(FIRST.did, "interactions", [],
                                        actors=[{"did": "did:plc:visible", "handle": "new.example"}])
    monkeypatch.setattr(bot_analytics, "settings", replace(settings, respect_no_unauthenticated=True))
    events = await bot_analytics.activity(FIRST.did, NOW, NOW + timedelta(hours=1))
    assert [(row["uri"], row["followers_count"], row["handle"]) for row in events] == [
        ("like:visible", 12345, "new.example"),
    ]
