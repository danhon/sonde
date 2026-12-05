"""The combined Bot digest, from stored reporting data through SMTP."""

import asyncio
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta

import aiosmtplib
import pytest

from sonde.config import settings
from tests.fakes import actor, verified


SPRING_START = "2024-03-10T08:00:00+00:00"
SPRING_END = "2024-03-11T07:00:00+00:00"
SPRING_RUN = "2024-03-11T21:00:00+00:00"


def at(timestamp):
    return datetime.fromisoformat(timestamp)


@pytest.fixture
def digest(db):
    from sonde.notify import bot_digest

    return bot_digest


@pytest.fixture
def outbox(monkeypatch):
    messages = []

    async def collect(message, **kwargs):
        messages.append(message)

    monkeypatch.setattr(aiosmtplib, "send", collect)
    monkeypatch.setattr(settings.__class__, "smtp_configured", True)
    monkeypatch.setenv("SERVICE_HOST", "sonde.example.test")
    return messages


async def enroll(did, label, *, when="2024-03-01T00:00:00+00:00"):
    from sonde.bot_accounts import BotAccount
    from sonde.db import bot_analytics

    await bot_analytics.ensure_account(
        BotAccount(did, label, "SONDE_BOT_TEST_APP_PASSWORD"), at(when),
    )


async def record(did, *, start=SPRING_START, end=SPRING_END, events=(), posts=()):
    from sonde.db import bot_analytics

    await bot_analytics.save_collection(
        did, "interactions", [event for event, _ in events],
        actors=[profile for _, profile in events], starts_at=at(start), ends_at=at(end),
    )
    await bot_analytics.save_collection(
        did, "posts", list(posts), starts_at=at(start), ends_at=at(end),
    )


def event(profile, kind, moment, *, key=None, subject=None):
    did = profile["did"]
    collection = kind if kind in ("like", "repost") else "post"
    return ({
        "uri": f"at://{did}/app.bsky.feed.{collection}/{key or kind}",
        "kind": kind,
        "actor_did": did,
        "subject_uri": subject,
        "occurred_at": moment.isoformat(),
    }, profile)


def post(did, moment):
    return {
        "uri": f"at://{did}/app.bsky.feed.post/abc",
        "kind": "original",
        "text": "A post from the bot",
        "published_at": moment.isoformat(),
    }


@pytest.mark.parametrize(("start", "end", "now", "day"), [
    (SPRING_START, SPRING_END, SPRING_RUN, "2024-03-10"),
    ("2024-11-03T07:00:00+00:00", "2024-11-04T08:00:00+00:00",
     "2024-11-04T22:00:00+00:00", "2024-11-03"),
])
async def test_digest_counts_exactly_the_previous_pacific_calendar_day(
        digest, outbox, start, end, now, day):
    did = "did:plc:pipe"
    await enroll(did, "Big Pipe 💧")
    profile = actor("did:plc:listener", followersCount=2)
    tick = timedelta(seconds=1)
    await record(did, start=start, end=end, events=[
        event(profile, "like", at(start) - tick, key="before"),
        event(profile, "like", at(start), key="first"),
        event(profile, "reply", at(end) - tick),
        event(profile, "like", at(end), key="after"),
    ], posts=[post(did, at(start))])

    assert (await digest.run_digest(at(now)))["sent"] is True
    message, = outbox
    assert "Bot digest" in message["Subject"]
    assert day in message["Subject"]
    assert message.as_bytes().isascii()
    plain = message.get_body(preferencelist=("plain",)).get_content()
    html = message.get_body(preferencelist=("html",)).get_content()
    for body in [plain, html]:
        assert "Big Pipe 💧" in body
        assert "1 like" in body and "1 reply" in body and "0 reposts" in body
        assert "0 quotes" in body and "0 mentions" in body
        assert "1 published post" in body
        assert f"https://sonde.example.test/bots/{did}?day={day}" in body
        assert "Incomplete" not in body


async def test_combined_digest_limits_examples_per_bot_with_sonde_notability(
        digest, outbox, monkeypatch):
    from sonde.notify import alerts

    monkeypatch.setattr(alerts, "settings", replace(settings, large_account_followers=100))
    first, second = "did:plc:pipe", "did:plc:fleet"
    await enroll(first, "Big Pipe")
    await enroll(second, "Starfleet")
    actors = [
        verified("did:plc:verified"),
        actor("did:plc:verifier", verification={"trustedVerifierStatus": "valid"}),
        actor("did:plc:above", followersCount=101),
        verified("did:plc:older"),
        actor("did:plc:cutoff", followersCount=100),
        actor("did:plc:invalid", verification={"verifiedStatus": "invalid"}),
    ]
    await record(first, events=[
        event(profile, "mention", at(SPRING_END) - timedelta(minutes=60 - index))
        for index, profile in enumerate(reversed(actors))
    ])
    await record(second, events=[
        event(verified("did:plc:second"), "quote", at(SPRING_START)),
    ])

    await digest.run_digest(at(SPRING_RUN))
    message, = outbox
    html = message.get_body(preferencelist=("html",)).get_content()
    assert "6 mentions" in html and "1 quote" in html
    for name in ["verified", "verifier", "above", "second"]:
        assert f"@{name}.bsky.social" in html
    for name in ["older", "cutoff", "invalid"]:
        assert f"@{name}.bsky.social" not in html
    assert 'src="https://' not in html


async def test_examples_link_to_bluesky_posts_or_to_the_actors_profile(digest, outbox):
    did = "did:plc:pipe"
    await enroll(did, "Big Pipe")
    subject = f"at://{did}/app.bsky.feed.post/abc"
    await record(did, events=[
        event(verified("did:plc:reply"), "reply", at(SPRING_START), subject=subject),
        event(verified("did:plc:liker"), "like", at(SPRING_START), subject=subject),
        event(verified("did:web:listener.example%3A8443"), "repost", at(SPRING_START),
              subject="javascript:alert(1)"),
    ])

    await digest.run_digest(at(SPRING_RUN))
    message, = outbox
    plain = message.get_body(preferencelist=("plain",)).get_content()
    html = message.get_body(preferencelist=("html",)).get_content()
    for url in [
        "https://bsky.app/profile/did:plc:reply/post/reply",
        "https://bsky.app/profile/did:plc:pipe/post/abc",
        "https://bsky.app/profile/did:web:listener.example%253A8443",
    ]:
        assert f'href="{url}"' in html
        assert url in plain
    assert "javascript:" not in html
    assert "javascript:" not in plain


async def test_output_only_and_later_enrollment_do_not_trigger_mail(digest, outbox):
    await enroll("did:plc:pipe", "Big Pipe")
    await record("did:plc:pipe", posts=[post("did:plc:pipe", at(SPRING_START))])
    await enroll("did:plc:fleet", "Starfleet", when=SPRING_END)

    assert (await digest.run_digest(at(SPRING_RUN)))["sent"] is False
    assert outbox == []


async def test_a_collection_gap_triggers_mail_without_inbound_activity(digest, outbox):
    await enroll("did:plc:pipe", "Big Pipe")
    await record("did:plc:pipe", end="2024-03-11T06:59:59+00:00")

    await digest.run_digest(at(SPRING_RUN))
    message, = outbox
    plain = message.get_body(preferencelist=("plain",)).get_content().lower()
    assert "big pipe" in plain and "0 likes" in plain
    assert "incomplete" in plain and "interactions" in plain and "posts" in plain


async def test_a_failed_collection_attempt_is_reported_without_raw_error(digest, outbox):
    from sonde.db import bot_analytics

    did = "did:plc:pipe"
    await enroll(did, "Big Pipe")
    await record(did)
    await bot_analytics.finish_collection(
        did, at(SPRING_START), error="exception from upstream",
    )

    await digest.run_digest(at(SPRING_RUN))
    message, = outbox
    plain = message.get_body(preferencelist=("plain",)).get_content()
    assert "collection attempt failed" in plain.lower()
    assert "exception from upstream" not in plain


async def test_digest_claim_prevents_concurrent_and_out_of_order_duplicates(digest, outbox):
    did = "did:plc:pipe"
    await enroll(did, "Big Pipe")
    await record(did, events=[event(actor("did:plc:listener"), "like", at(SPRING_START))])

    now = at(SPRING_RUN)
    results = await asyncio.gather(digest.run_digest(now), digest.run_digest(now))
    assert sorted(result["sent"] for result in results) == [False, True]
    assert (await digest.run_digest(now + timedelta(days=1)))["sent"] is True
    assert (await digest.run_digest(now))["sent"] is False
    assert len(outbox) == 2


async def test_an_ambiguous_smtp_failure_keeps_the_committed_claim(
        digest, outbox, db, monkeypatch):
    from sonde.notify.smtp import DeliveryError

    await enroll("did:plc:pipe", "Big Pipe")
    attempts = 0

    async def fail_during_send(message, **kwargs):
        nonlocal attempts
        attempts += 1
        with sqlite3.connect(db._db_path) as reader:
            row = reader.execute(
                "SELECT 1 FROM meta WHERE key = ?", ("bot_digest_claim:2024-03-10",),
            ).fetchone()
        assert row == (1,)
        raise aiosmtplib.SMTPServerDisconnected("connection lost during delivery")

    monkeypatch.setattr(aiosmtplib, "send", fail_during_send)
    with pytest.raises(DeliveryError, match="SMTPServerDisconnected"):
        await digest.run_digest(at(SPRING_RUN))
    assert (await digest.run_digest(at(SPRING_RUN)))["sent"] is False
    assert attempts == 1
    runs = await db.recent_runs(10)
    assert any(run["kind"] == "bot_digest" and run["status"] == "failed" for run in runs)


async def test_unconfigured_smtp_does_not_consume_delivery_claim(digest, outbox, monkeypatch):
    await enroll("did:plc:pipe", "Big Pipe")
    monkeypatch.setattr(settings.__class__, "smtp_configured", False)
    assert (await digest.run_digest(at(SPRING_RUN)))["sent"] is False

    monkeypatch.setattr(settings.__class__, "smtp_configured", True)
    assert (await digest.run_digest(at(SPRING_RUN)))["sent"] is True
    assert len(outbox) == 1
