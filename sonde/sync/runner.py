"""Follower sweeps.

Arrivals and departures cost wildly different amounts, so they don't share a
schedule. The follower list is newest-follow-first (verified: page 115 held no
account created after Aug 2023, while page 1 held one created two days prior),
so a new follower is always at the head — 1–2 calls. A departure is an
*absence*, provable only by walking all 115 pages.

Integrity rules, in the order they matter:

1. The cursor is the only end-of-list signal (enforced in api.graph).
2. Hydration maps by DID, never by position (enforced in api.graph).
3. Only a COMPLETE FULL sweep may compute departures. Head sweeps never can —
   they deliberately don't see most of the list.
4. A follower is lost only after N consecutive complete full sweeps miss them.
   `missed_sweeps` resets to 0 on any sighting, head sweep included.
5. A sweep that would mark more than MASS_DEPARTURE_PCT of followers lost halts
   and records `needs_review` instead of writing events. The banner carries an
   override, so a genuine mass departure can't wedge the app forever.
"""

from __future__ import annotations

import logging

from sonde.api.client import BlueskyClient
from sonde.api.graph import get_profile, iter_followers
from sonde.config import settings
from sonde.db import store
from sonde.jobs import registry

log = logging.getLogger("sonde.sync")


async def head_sweep(client: BlueskyClient | None = None) -> dict:
    """Cheap check for new followers.

    Pages from the top until a page yields no unknown DIDs, then stops. Usually
    one page; extends by itself if hundreds arrive at once. Never computes
    departures — it doesn't see enough of the list to have an opinion.
    """
    owns_client = client is None
    client = client or BlueskyClient()
    run_id = await store.start_run("head")
    pages = arrivals = returns = seen = 0
    status = "ok"
    capped = False
    try:
        known = await store.known_dids()
        if not known or await store.follower_baseline_pending():
            # Nothing known means every page looks new, so there is no early
            # exit to find. That is the full sweep's job; don't burn 115 calls
            # here every 15 minutes.
            log.info("head sweep skipped — no baseline yet, waiting for a full sweep")
            await store.finish_run(run_id, status="ok", completed=1, api_calls=0)
            return {
                "status": "ok", "kind": "head", "pages": 0, "seen": 0,
                "arrivals": 0, "returns": 0, "skipped": "no baseline",
                "api_calls": 0,
            }

        async for page, actors in iter_followers(
            client, settings.actor, limit=settings.head_sweep_max_pages
        ):
            pages, seen = page, seen + len(actors)
            unknown = [a for a in actors if a.get("did") not in known]
            a, r = await store.record_follower_sightings(
                actors, (page - 1) * settings.page_size, backfilled=False,
            )
            arrivals += a
            returns += r
            if not unknown:
                break  # caught up with what we already knew
            known.update(a["did"] for a in actors if a.get("did"))
        else:
            capped = pages >= settings.head_sweep_max_pages
            if capped:
                log.warning(
                    "head sweep hit its %d-page cap with arrivals still appearing; "
                    "the full sweep will reconcile", settings.head_sweep_max_pages,
                )
    except Exception as exc:  # noqa: BLE001 - recorded, then re-raised
        status = "failed"
        await store.finish_run(run_id, status=status, error=str(exc), api_calls=client.calls)
        log.exception("head sweep failed")
        raise
    finally:
        if owns_client:
            await client.aclose()

    await store.finish_run(
        run_id, status=status, completed=1, pages_fetched=pages, actors_seen=seen,
        new_followers=arrivals, api_calls=client.calls,
    )
    return {
        "status": status, "kind": "head", "pages": pages, "seen": seen,
        "arrivals": arrivals, "returns": returns, "capped": capped,
        "api_calls": client.calls,
    }


async def full_sweep(client: BlueskyClient | None = None) -> dict:
    """Walk the entire follower list; the only sweep allowed to mark departures."""
    owns_client = client is None
    client = client or BlueskyClient()
    started_at = store.utcnow()
    run_id = await store.start_run("full")
    pages = arrivals = returns = seen = 0
    present: set[str] = set()
    status = "ok"
    completed = False

    try:
        first_ever = await store.begin_follower_baseline()
        if first_ever:
            log.info("importing the existing follower list as backfill")
        async for page, actors in iter_followers(client, settings.actor):
            pages, seen = page, seen + len(actors)
            present.update(a["did"] for a in actors if a.get("did"))
            a, r = await store.record_follower_sightings(
                actors, (page - 1) * settings.page_size, backfilled=first_ever
            )
            arrivals += a
            returns += r
            followers = "follower" if seen == 1 else "followers"
            registry.progress("full", page, unit="pages", detail=f"{seen:,} {followers} seen")
            # Throttled: an interrupted sweep should leave a record of how far
            # it reached, without a write per page.
            if page % 10 == 0:
                await store.record_progress(
                    run_id, pages=page, actors=seen, calls=client.calls
                )
                if first_ever:
                    log.info("first follower import: %d pages fetched, %d followers seen", page, seen)
        completed = True

        # Trend the reported-vs-tracked gap; 1 extra call.
        try:
            me = await get_profile(client, settings.actor)
            if me.get("followersCount") is not None:
                await store.set_meta("followers_reported", str(me["followersCount"]))
            if me.get("did"):
                await store.set_meta("subject_did", me["did"])
        except Exception:
            log.warning("could not refresh reported follower count", exc_info=True)

        lost, status = await store.confirm_follower_departures(present, started_at)
        if status == "needs_review":
            log.error("departures exceeded the %.1f%% threshold and need review",
                      settings.mass_departure_pct)
    except Exception as exc:  # noqa: BLE001
        await store.finish_run(
            run_id, status="failed", completed=int(completed), error=str(exc),
            pages_fetched=pages, actors_seen=seen, api_calls=client.calls,
        )
        log.exception("full sweep failed")
        raise
    finally:
        if owns_client:
            await client.aclose()

    await store.finish_run(
        run_id, status=status, completed=1, pages_fetched=pages, actors_seen=seen,
        new_followers=arrivals, lost_followers=len(lost), api_calls=client.calls,
    )
    if first_ever and status == "ok":
        log.info("first follower import complete: %d pages fetched, %d followers seen", pages, seen)
    return {
        "status": status, "kind": "full", "pages": pages, "seen": seen,
        "arrivals": arrivals, "returns": returns, "departures": len(lost),
        "backfilled": first_ever, "api_calls": client.calls,
    }


async def accept_pending_departures() -> int:
    """Operator override for a halted sweep (rule 5). Returns how many were applied."""
    confirmed = await store.accept_follower_departures()
    run_id = await store.start_run("full")
    await store.finish_run(
        run_id, status="overridden", completed=1, lost_followers=confirmed,
    )
    return confirmed
