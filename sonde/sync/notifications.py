"""The light notifications check, meant to run after each head sweep.

The 6-hourly interactions sync walks notifications too, but six hours is too
late to tell the operator that someone notable liked a post. This reads only
what arrived since it last looked, stores it, and leaves every recent like or
repost author with current verification and a follower count, so whoever
judges notability next has what it needs.

Three rules:

- **The marker moves only after the rows are stored.** A check that fails
  partway stores nothing and leaves the marker, so the next one reads the
  same notifications again; the table's unique key absorbs the overlap.
- **It never calls `updateSeen`.** Reading must not change what the operator
  sees as unread in the Bluesky app.
- **Authors get an `actors` row, never a `follower_state` row.** A stranger
  who likes a post is someone sonde knows about, not a follower.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sonde.api.client import BlueskyClient
from sonde.api.graph import batched, get_profiles
from sonde.config import settings
from sonde.db import store
from sonde.sync.interactions import (
    NOTIFICATIONS_CHECKED_KEY,
    collect_recent_notifications,
)

log = logging.getLogger("sonde.notifications")

# Where the last successful check stopped: the newest `indexedAt` it stored.
MARKER_KEY = NOTIFICATIONS_CHECKED_KEY

# How far back a like or repost still has its author's count refreshed. It
# matches the 48-hour alert lookback, so an author whose lookup failed is
# retried on later checks for as long as the like could still be alerted.
REFRESH_WINDOW_HOURS = 48


async def check_notifications(client: BlueskyClient) -> dict:
    """Read new notifications, store them, and refresh their authors' counts.

    Never raises for an API failure: it returns `status: "failed"` with the
    marker untouched, so a caller can carry on with what is already stored.
    """
    try:
        scan = await collect_recent_notifications(client)
    except Exception as exc:  # noqa: BLE001
        log.warning("notifications check failed: %s", exc)
        # Recorded as a run only when it fails: the digest's health section
        # and /status read failures from sync_runs, and an ok run every 15
        # minutes would only crowd out the sweeps there.
        run_id = await store.start_run("notifications")
        await store.finish_run(run_id, status="failed", error=str(exc)[:300])
        return {"status": "failed", "error": str(exc), "stored": 0, "refreshed": 0}

    # After the marker on purpose: a getProfiles failure must not make the
    # next check re-read notifications. The lookup is driven from the table,
    # so a failed one is simply retried next time.
    refreshed, refresh_error = await _refresh_counts(client)
    # The digest names each post by its first line, alerts on or off.
    await fetch_previews(client, await _notable_subjects())
    result = {"status": "ok", "stored": scan.stored, "pages": scan.pages,
              "refreshed": refreshed, "coverage": scan.outcome}
    if refresh_error:
        result["refresh_error"] = refresh_error
    return result


async def _refresh_counts(client: BlueskyClient) -> tuple[int, str | None]:
    dids = await store.authors_needing_counts(
        since_hours=REFRESH_WINDOW_HOURS,
        max_age_days=settings.follower_count_max_age_days)
    refreshed = 0
    try:
        for batch in batched(dids, settings.profiles_batch):
            found, missing = await get_profiles(client, batch)
            for did, profile in found.items():
                await store.apply_detailed_profile(did, profile)
                refreshed += 1
            # Not asked about again every check; a later lookup that finds
            # them (the hydration) clears the mark.
            await store.mark_unservable(missing)
            await store.commit()
    except Exception as exc:  # noqa: BLE001
        log.warning("follower count refresh failed after %d: %s", refreshed, exc)
        await store.commit()
        return refreshed, str(exc)
    return refreshed, None


# getPosts accepts at most 25 URIs a call.
POSTS_BATCH = 25


async def _notable_subjects() -> list[str]:
    since = datetime.now(timezone.utc) - timedelta(hours=REFRESH_WINDOW_HOURS)
    rows = await store.notable_interactions_since(since.isoformat(timespec="seconds"))
    return list(dict.fromkeys(r["subject"] for r in rows if r.get("subject")))


async def fetch_preview_batch(client: BlueskyClient, uris: list[str]) -> dict[str, str | None]:
    """A successful omission is cacheable. A malformed response is retryable."""
    data = await client.xrpc("app.bsky.feed.getPosts", {"uris": uris})
    posts = data.get("posts") if isinstance(data, dict) else None
    if not isinstance(posts, list):
        raise ValueError("Bluesky returned an invalid posts response")
    found = {}
    for post in posts:
        record = post.get("record") if isinstance(post, dict) else None
        if not isinstance(record, dict) or not isinstance(post.get("uri"), str):
            raise ValueError("Bluesky returned an invalid post")
        text = record.get("text")
        found[post["uri"]] = text if isinstance(text, str) else None
    return {uri: found.get(uri) for uri in uris}


async def fetch_previews(client: BlueskyClient, uris: list[str]) -> dict[str, str | None]:
    """Each post's text, from the cache or getPosts. Best effort: a failed
    lookup costs the first line, never the email or the check.

    A post getPosts does not return (deleted) is cached as None, so it is not
    asked for again."""
    cached = await store.post_previews(uris)
    missing = [u for u in uris if u and u not in cached]
    fetched: dict[str, str | None] = {}
    try:
        for i in range(0, len(missing), POSTS_BATCH):
            batch = missing[i:i + POSTS_BATCH]
            fetched.update(await fetch_preview_batch(client, batch))
    except Exception as exc:  # noqa: BLE001
        log.warning("getPosts failed; going on without post text: %s", exc)
    await store.save_post_previews(fetched, only_missing=True)
    return {**cached, **fetched}
