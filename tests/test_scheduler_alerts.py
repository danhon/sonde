"""At most one alert email every 30 minutes.

The gate sits in `_alert_after_sweep`, in front of both alert jobs, and keys on
when an email actually left. Not on when a sweep tried: a run that finds nothing
to say sends nothing and must not hold the next real alert back.

The two ways this could be wrong are both tested here: an email too soon after
the last one, and a real alert delayed behind a send that never happened.
"""

from datetime import datetime, timedelta, timezone

import pytest

from sonde import scheduler
from sonde.api.auth import authenticator
from sonde.config import settings
from sonde.db import store
from sonde.notify import interaction_alerts
from tests.fakes import verified


@pytest.fixture(autouse=True)
async def _db(tmp_path):
    store.set_db_path(str(tmp_path / "gate.db"))
    await store.connect()
    yield
    await store.close()
    store.set_db_path(None)


@pytest.fixture
def calls(monkeypatch):
    """Record which alert jobs the sweep would have run."""
    seen = []

    async def arrivals():
        seen.append("arrivals")

    async def likes(*, send=True):
        seen.append("likes" if send else "likes (read only)")

    monkeypatch.setattr(scheduler, "run_alerts", arrivals)
    monkeypatch.setattr(scheduler, "run_interaction_alerts", likes)
    return seen


async def sent_arrival(minutes_ago: float) -> None:
    """One arrival that really was emailed, then aged."""
    await store.upsert_actor(verified("did:plc:v"))
    await store.mark_seen("did:plc:v", 0)
    await store.add_event("did:plc:v", "followed")
    await store.commit()
    rows = await store.alert_candidates(
        since_iso="2000-01-01T00:00:00+00:00", after_event_id=0
    )
    await store.claim_alerts(rows)
    await store.mark_alerts_sent([r["event_id"] for r in rows])
    db = await store._db()
    when = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    await db.execute("UPDATE verified_alerts SET sent_at = ?", (when,))
    await store.commit()


async def test_the_first_email_goes(calls):
    await scheduler._alert_after_sweep()
    assert calls == ["arrivals", "likes"]


async def test_a_second_email_inside_thirty_minutes_is_skipped(calls):
    await sent_arrival(minutes_ago=5)
    await scheduler._alert_after_sweep()
    # No arrival email, no like email — but the notifications read still runs.
    assert calls == ["likes (read only)"]


async def test_an_email_after_thirty_minutes_goes(calls):
    await sent_arrival(minutes_ago=31)
    await scheduler._alert_after_sweep()
    assert calls == ["arrivals", "likes"]


async def test_the_interval_is_a_setting(calls, monkeypatch):
    monkeypatch.setitem(settings.__dict__, "alert_interval_minutes", 60)
    await sent_arrival(minutes_ago=45)
    await scheduler._alert_after_sweep()
    assert calls == ["likes (read only)"]


async def test_a_failed_send_does_not_hold_the_next_one(calls):
    await sent_arrival(minutes_ago=2)
    db = await store._db()
    await db.execute("UPDATE verified_alerts SET sent_at = NULL, error = 'boom'")
    await store.commit()

    await scheduler._alert_after_sweep()
    assert calls == ["arrivals", "likes"]


async def test_a_like_email_holds_an_arrival_email_back(calls):
    """One gate for both kinds, so two emails never land a minute apart."""
    db = await store._db()
    await db.execute(
        "INSERT INTO interaction_alerts (interaction_id, did, claimed_at, sent_at)"
        " VALUES (?,?,?,?)",
        (1, "did:plc:v", datetime.now(timezone.utc).isoformat(),
         datetime.now(timezone.utc).isoformat()),
    )
    await store.commit()

    await scheduler._alert_after_sweep()
    assert calls == ["likes (read only)"]


async def test_two_kinds_waiting_together_is_still_one_email(monkeypatch):
    """The gate must be re-read after the first email, not computed once."""
    seen = []

    async def arrivals():
        seen.append("arrivals")
        now = datetime.now(timezone.utc).isoformat()
        db = await store._db()
        await db.execute(
            "INSERT INTO verified_alerts (event_id, did, claimed_at, sent_at)"
            " VALUES (1, 'did:plc:x', ?, ?)", (now, now))
        await store.commit()

    async def likes(*, send=True):
        seen.append(("likes", send))

    monkeypatch.setattr(scheduler, "run_alerts", arrivals)
    monkeypatch.setattr(scheduler, "run_interaction_alerts", likes)

    await scheduler._alert_after_sweep()
    assert seen == ["arrivals", ("likes", False)]


async def test_a_sweep_that_finished_a_little_early_still_counts_as_thirty_minutes(calls):
    """The age is measured when a sweep starts, so it is always a few seconds short."""
    await sent_arrival(minutes_ago=29.9)
    await scheduler._alert_after_sweep()
    assert calls == ["arrivals", "likes"]


async def test_slack_does_not_let_an_email_out_at_fifteen_minutes(calls):
    await sent_arrival(minutes_ago=15)
    await scheduler._alert_after_sweep()
    assert calls == ["likes (read only)"]


async def test_a_broken_gate_does_not_fail_the_sweep(calls, monkeypatch):
    async def boom():
        raise RuntimeError("database is gone")

    monkeypatch.setattr(store, "last_alert_email_at", boom)
    await scheduler._alert_after_sweep()
    assert calls == ["arrivals", "likes"]


async def test_notifications_are_skipped_without_a_bluesky_app_password(monkeypatch):
    monkeypatch.setitem(settings.__dict__, "enable_interaction_alerts", False)

    async def unexpected_check(_client):
        pytest.fail("an unauthenticated follower sweep tried to read notifications")

    monkeypatch.setattr(interaction_alerts, "check_notifications", unexpected_check)

    result = await scheduler.run_interaction_alerts()

    assert result["status"] == "ok"
    assert result["check"]["skipped"] == "Bluesky app password not configured"
    assert await store.recent_runs() == []


async def test_configured_notification_failures_are_still_reported(monkeypatch):
    monkeypatch.setitem(settings.__dict__, "enable_interaction_alerts", False)
    monkeypatch.setattr(authenticator, "identifier", "example.bsky.social")
    monkeypatch.setattr(authenticator, "password", "fake-app-password")
    monkeypatch.setattr(authenticator, "last_error", "createSession returned 401")

    async def failed_check(_client):
        return {"status": "failed", "error": authenticator.last_error}

    monkeypatch.setattr(interaction_alerts, "check_notifications", failed_check)

    result = await scheduler.run_interaction_alerts()

    assert result["status"] == "failed"
    assert result["check"]["error"] == "createSession returned 401"
