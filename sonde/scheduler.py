"""APScheduler wiring — head sweep often and cheap, full sweep slowly."""

from __future__ import annotations

import logging

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI

from sonde.bot_accounts import PACIFIC, configured_accounts
from sonde.config import settings
from sonde.db import bot_analytics as bot_store, store
from sonde.jobs import registry
from sonde.sync import runner

log = logging.getLogger("sonde.scheduler")


async def run_alerts() -> dict:
    from sonde.notify import alerts

    return await registry.run("alerts", alerts.run_alerts)


async def run_interaction_alerts(*, send: bool = True) -> dict:
    """Check for notifications when configured. Email only when `send` is true."""
    from sonde.notify import interaction_alerts

    return await registry.run(
        "like-alerts", lambda: interaction_alerts.run_interaction_alerts(send=send)
    )


async def _alert_after_sweep() -> None:
    """Turn whatever the sweep just recorded into email, if it earned one.

    Deliberately here and not in `sync/runner.py`: SMTP latency must not extend
    a sweep and an SMTP failure must not fail one. Hanging off the sweeps rather
    than a timer of its own also means the 15-minute head sweep is what drives
    the retry path, so there is no second schedule to reason about.

    One email per `alert_interval_minutes`, both kinds together (sonde#16). The
    gate reads when an email last actually left, not when a sweep last tried:
    most sweeps have nothing to say, and a sweep that emailed nothing must not
    hold the next real alert back. A failed send leaves `sent_at` NULL, so it
    is simply retried on the next sweep.
    """
    send = await _alert_due()
    if send:
        try:
            await run_alerts()
        except Exception:  # noqa: BLE001 - a broken mailer must not break syncing
            log.exception("notable arrival alerts failed")
        # Re-read: the arrival email may just have gone, and the two kinds share
        # one gate. Computing `send` once would let both out in one sweep.
        send = await _alert_due()
    # For authenticated installs, the light notifications check runs even
    # inside the email interval because its rows feed the digest.
    # Its own try: a failure here must not cost arrival alerts, nor the other
    # way round.
    try:
        await run_interaction_alerts(send=send)
    except Exception:  # noqa: BLE001
        log.exception("notable like and repost alerts failed")


# A sweep takes a few seconds to notice it is due and a few more to record that
# the email left, so the age measured two sweeps later is always slightly short
# of the interval. Without this the email waits a third sweep: 45 minutes.
GATE_SLACK_SECONDS = 5 * 60


async def _alert_due() -> bool:
    """Whether an alert email may go out now: not more than one per interval.

    A failure here must not fail the sweep, which is the rule this whole
    function already lives under. If the gate cannot be read it is treated as
    open: the send path fails safely on its own (claims are written before the
    send and the digest backstops anything missed).
    """
    try:
        last = await store.last_alert_email_at()
    except Exception:  # noqa: BLE001
        log.exception("could not read the alert gate; treating it as open")
        return True
    if last is None:
        return True
    age = (datetime.now(timezone.utc) - last).total_seconds()
    if age < settings.alert_interval_minutes * 60 - GATE_SLACK_SECONDS:
        log.debug("alert email %.0fs ago; holding this sweep", age)
        return False
    return True


async def run_head() -> dict:
    result = await registry.run("head", runner.head_sweep)
    await _alert_after_sweep()
    return result


async def run_full() -> dict:
    result = await registry.run("full", runner.full_sweep)
    await _alert_after_sweep()
    return result


async def run_hydrate() -> dict:
    from sonde.sync import profiles

    return await registry.run("hydrate", lambda: profiles.hydrate(limit=1000))


async def run_follows() -> dict:
    from sonde.sync import mutuals

    return await registry.run("follows", mutuals.sync_follows)


async def run_affinity() -> dict:
    """Monthly: rosters, the affinity index, then institution rematching."""
    from sonde.sync import affinity, profiles

    async def job() -> dict:
        await store.seed_institutions()
        await store.discover_institutions_from_issuers()
        rosters = await affinity.fetch_rosters()
        index = await affinity.build_index()
        matches = await store.apply_institution_matches()
        await profiles.rescore()
        return {"rosters": rosters, "index": index, "institutions": matches}

    return await registry.run("affinity", job)


async def run_posts() -> dict:
    from sonde.sync import posts

    return await registry.run("posts", posts.fetch_posts)


async def run_moderation() -> dict:
    from sonde.sync import moderation

    return await registry.run("moderation", moderation.sync_lists)


async def run_relevance() -> dict:
    from sonde.sync import relevance

    return await registry.run("relevance", relevance.enrich)


async def run_external() -> dict:
    """Wikidata bulk join, then pageviews for whatever it matched."""
    from sonde.external import wikidata, wikipedia

    async def job() -> dict:
        mapping = await wikidata.refresh()
        views = await wikipedia.refresh()
        return {"wikidata": mapping, "pageviews": views}

    return await registry.run("external", job)


async def run_interactions() -> dict:
    from sonde.sync import interactions

    return await registry.run("interactions", interactions.sync)


async def run_digest() -> dict:
    from sonde.notify import digest

    return await registry.run("digest", digest.run_digest)


async def run_nightly() -> dict:
    """Daily rollup then snapshot, in that order so the backup includes it."""
    from sonde.sync import backup

    async def job() -> dict:
        snap = await store.record_daily_snapshot()
        result = await backup.snapshot()
        return {**result, "snapshot": snap}

    return await registry.run("nightly", job)


# Interval jobs and how long they may go unrun before startup catches them up.
# The scheduler's own timers are in-memory, so a restart resets every interval:
# deploy more often than a job's interval and it would otherwise never fire.
# `cron` jobs (nightly, affinity) are absolute and need no catch-up.
CATCH_UP: dict[str, tuple[str, int]] = {
    "full": ("full", 6 * 3600),
    "hydrate": ("hydrate", 3600),
    "follows": ("follows", 24 * 3600),
    "posts": ("posts", 2 * 3600),
    "moderation": ("moderation", 12 * 3600),
    "interactions": ("interactions", 6 * 3600),
}


async def _catch_up(scheduler: AsyncIOScheduler) -> list[str]:
    """Run anything that is overdue, staggered so they don't all fire at once."""
    ages = await store.last_run_ages()
    overdue = []
    for job_id, (kind, interval) in CATCH_UP.items():
        age = ages.get(kind)
        if age is None or age >= interval:
            overdue.append(job_id)

    # 116 + 40 + 46 calls arriving together would queue behind the rate limiter
    # and starve the head sweep. Space them out.
    for position, job_id in enumerate(overdue):
        scheduler.add_job(
            scheduler.get_job(job_id).func,
            "date",
            run_date=datetime.now(timezone.utc) + timedelta(seconds=30 + position * 90),
            id=f"catchup-{job_id}",
            replace_existing=True,
        )
    return overdue


async def run_bot_collection() -> dict:
    from sonde.sync import bot_analytics

    return await registry.run("bot-collection", bot_analytics.collect)


async def run_bot_digest() -> dict:
    from sonde.notify import bot_digest

    return await registry.run("bot-digest", bot_digest.run_digest)


def attach_scheduler(app: FastAPI) -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone="UTC")
    bot_accounts, _ = configured_accounts()
    if bot_accounts:
        scheduler.add_job(
            run_bot_collection, "interval", minutes=15,
            next_run_time=datetime.now(timezone.utc) + timedelta(minutes=1),
            id="bot-collection", max_instances=1, coalesce=True, misfire_grace_time=300,
        )
        scheduler.add_job(
            run_bot_digest, "cron", hour=14, minute=0, timezone=PACIFIC,
            id="bot-digest", max_instances=1, coalesce=True, misfire_grace_time=3600,
        )

    scheduler.add_job(
        run_head, "interval", minutes=settings.head_sweep_minutes,
        id="head", max_instances=1, coalesce=True, misfire_grace_time=300,
    )
    scheduler.add_job(
        run_full, "interval", hours=settings.full_sweep_hours,
        id="full", max_instances=1, coalesce=True, misfire_grace_time=1800,
    )
    # Hydration is TTL-driven, so running hourly just tops up whatever has
    # aged out rather than doing bulk work each time.
    scheduler.add_job(
        run_hydrate, "interval", hours=1,
        id="hydrate", max_instances=1, coalesce=True, misfire_grace_time=1800,
    )
    # My own follow list: mutual detection, and the affinity index's source pool.
    scheduler.add_job(
        run_follows, "interval", hours=24,
        id="follows", max_instances=1, coalesce=True, misfire_grace_time=3600,
    )
    # Recent posts, tiered by the TTL: priority accounts refresh on every full
    # sweep, everyone else rolls round once a day.
    scheduler.add_job(
        run_posts, "interval", hours=2,
        id="posts", max_instances=1, coalesce=True, misfire_grace_time=3600,
    )
    # Curated moderation lists. Cheap, and membership changes slowly.
    scheduler.add_job(
        run_moderation, "interval", hours=12,
        id="moderation", max_instances=1, coalesce=True, misfire_grace_time=3600,
    )
    # Exact relevance. Auth-only, one call per actor, so it runs monthly over
    # the top slice and refines what the sampled index already covers.
    scheduler.add_job(
        run_relevance, "cron", day=3, hour=4, minute=25,
        id="relevance", max_instances=1, coalesce=True, misfire_grace_time=21600,
    )
    # Affinity index + rosters. Expensive (~4,300 calls) but monthly, and it is
    # the signal that answers "influential in MY network" rather than in general.
    scheduler.add_job(
        run_affinity, "cron", day=2, hour=4, minute=5,
        id="affinity", max_instances=1, coalesce=True, misfire_grace_time=21600,
    )
    # External reputation. The Wikidata join is one query; pageviews are ~15
    # calls a day for the ~1% of followers it matches.
    scheduler.add_job(
        run_external, "cron", day=4, hour=5, minute=10,
        id="external", max_instances=1, coalesce=True, misfire_grace_time=21600,
    )
    # Interactions: incremental after the first run, so a few dozen calls.
    scheduler.add_job(
        run_interactions, "interval", hours=6,
        id="interactions", max_instances=1, coalesce=True, misfire_grace_time=3600,
    )
    # Daily digest, pinned to a real timezone rather than a UTC hour — a UTC
    # cron would drift by an hour twice a year with daylight saving.
    try:
        digest_tz = ZoneInfo(settings.digest_timezone)
    except Exception:  # noqa: BLE001 - a bad TZ must not stop the scheduler
        log.warning("unknown timezone %r; scheduling the digest in UTC",
                    settings.digest_timezone)
        digest_tz = timezone.utc
    scheduler.add_job(
        run_digest, "cron", hour=settings.digest_hour, minute=settings.digest_minute,
        timezone=digest_tz, id="digest", max_instances=1, coalesce=True,
        misfire_grace_time=3600,
    )
    # Rollup + snapshot. follow_events cannot be re-fetched from Bluesky and
    # Docker volumes on ubuntuplex are not backed up, so this is the only thing
    # standing between a volume loss and losing the point of the app.
    scheduler.add_job(
        run_nightly, "cron", hour=3, minute=17,
        id="nightly", max_instances=1, coalesce=True, misfire_grace_time=7200,
    )

    # The status endpoint needs next_run_time, so the scheduler has to be
    # reachable from the request handlers.
    app.state.scheduler = scheduler

    async def start_scheduler() -> None:
        if scheduler.running:
            return
        await store.connect()
        await bot_store.sync_accounts(bot_accounts, datetime.now(timezone.utc))
        # A restart mid-job leaves rows stuck at `running` forever.
        orphaned = await store.reconcile_orphaned_runs()
        if orphaned:
            log.info("marked %d interrupted run(s) left by a restart", orphaned)
        scheduler.start()
        log.info(
            "scheduler started — head every %dm, full every %dh",
            settings.head_sweep_minutes, settings.full_sweep_hours,
        )
        # Import immediately, including after a restart partway through. Rows
        # from an interrupted import do not establish a complete baseline.
        if not await store.follower_baseline_ready():
            scheduler.add_job(run_full, id="bootstrap", replace_existing=True)
        else:
            # Otherwise the app looks dead for HEAD_SWEEP_MINUTES after every
            # deploy. A head sweep is 1-2 calls.
            scheduler.add_job(run_head, id="startup-head", replace_existing=True)
            caught = await _catch_up(scheduler)
            if caught:
                log.info(
                    "overdue after restart, catching up: %s", ", ".join(caught)
                )

    app.state.start_scheduler = start_scheduler

    @app.on_event("startup")
    async def _startup() -> None:
        from sonde.web.setup import import_pending

        if settings.actor and not import_pending(app):
            await start_scheduler()

    @app.on_event("shutdown")
    async def _shutdown() -> None:
        if scheduler.running:
            scheduler.shutdown(wait=False)
        await store.close()

    return scheduler
