"""Collect append-only interaction history from notifications and the author feed.

Bluesky keeps a finite, undocumented amount of history. The scheduled sync
keeps a separate watermark and unfinished cursor for each stream. The light
notifications check can add recent events without changing that coverage.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

import httpx

from sonde.api.auth import authenticator
from sonde.api.client import BlueskyClient
from sonde.config import settings
from sonde.db import store
from sonde.jobs import registry

log = logging.getLogger("sonde.interactions")

PAGE = 100
INBOUND_SYNCED_KEY = "interactions_inbound_synced_to"
OUTBOUND_SYNCED_KEY = "interactions_outbound_synced_to"
NOTIFICATIONS_CHECKED_KEY = "notifications_checked_to"
INTERESTING = {"like", "repost", "reply", "quote", "mention"}


@dataclass
class _Walk:
    stop_at: str | None
    oldest: str | None = None
    newest: str | None = None
    cursor: str | None = None
    seen_cursors: list[str] = field(default_factory=list)


@dataclass
class InteractionScan:
    rows: list[dict] = field(default_factory=list)
    authors: dict[str, dict] = field(default_factory=dict)
    pages: int = 0
    outcome: str = "capped"
    stored: int = 0


def _timestamp(value: str | None) -> str | None:
    """Normalize timestamp precision and offsets for chronological comparisons."""
    try:
        when = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    return when.replace(tzinfo=when.tzinfo or timezone.utc).astimezone(timezone.utc).isoformat(
        timespec="microseconds"
    )


def _parent_of(record: dict) -> str | None:
    reply = record.get("reply")
    parent = reply.get("parent") if isinstance(reply, dict) else None
    uri = parent.get("uri") if isinstance(parent, dict) else None
    return uri if isinstance(uri, str) and uri else None


def _thread_of(record: dict) -> str | None:
    reply = record.get("reply")
    root = reply.get("root") if isinstance(reply, dict) else None
    uri = root.get("uri") if isinstance(root, dict) else None
    return uri if isinstance(uri, str) and uri else _parent_of(record)


def _inbound_row(scan: InteractionScan, note: dict, when: str) -> None:
    author = (note.get("author") or {}).get("did")
    reason = note.get("reason")
    if reason not in INTERESTING or not author:
        return
    scan.authors.setdefault(author, note["author"])
    subject = note.get("reasonSubject")
    record = note.get("record")
    record = record if isinstance(record, dict) else {}
    scan.rows.append({
        "did": author, "direction": "inbound", "kind": reason, "uri": note.get("uri"),
        "subject": subject, "thread": _thread_of(record) or subject,
        "reply_parent": _parent_of(record) if reason == "reply" else None,
        "occurred_at": when,
    })


def _outbound_rows(scan: InteractionScan, item: dict, when: str) -> None:
    post = item.get("post") or {}
    uri = post.get("uri")
    record = post.get("record") or {}
    reason = item.get("reason") or {}
    if reason.get("$type", "").endswith("reasonRepost"):
        other = (post.get("author") or {}).get("did")
        if other:
            scan.rows.append({
                "did": other, "direction": "outbound", "kind": "repost",
                "uri": uri, "subject": uri, "thread": uri, "occurred_at": when,
            })
        return

    reply = item.get("reply") or {}
    parent = reply.get("parent") or {}
    parent_author = (parent.get("author") or {}).get("did")
    if parent_author:
        scan.rows.append({
            "did": parent_author, "direction": "outbound", "kind": "reply",
            "uri": uri, "subject": parent.get("uri"),
            "thread": _thread_of(record) or (reply.get("root") or {}).get("uri"),
            "occurred_at": when,
        })
    embedded = (record.get("embed") or {}).get("record") or {}
    quoted = embedded.get("uri") or (embedded.get("record") or {}).get("uri")
    if quoted and quoted.startswith("at://"):
        scan.rows.append({
            "did": quoted.split("/")[2], "direction": "outbound", "kind": "quote",
            "uri": uri, "subject": quoted, "thread": quoted, "occurred_at": when,
        })


def _feed_time(item: dict) -> str | None:
    # The feed places reposts by repost time, not the original post's time.
    return (item.get("reason") or {}).get("indexedAt") or (item.get("post") or {}).get("indexedAt")


def _rejected_cursor(exc: httpx.HTTPStatusError) -> bool:
    if exc.response.status_code != 400:
        return False
    try:
        error = exc.response.json()
    except ValueError:
        return False
    return isinstance(error, dict) and "cursor" in (
        str(error.get("error", "")) + " " + str(error.get("message", ""))
    ).lower()


async def _read_stream(client: BlueskyClient, *, inbound: bool, max_pages: int,
                       walk: _Walk, light: bool) -> InteractionScan:
    if inbound:
        method, key = "app.bsky.notification.listNotifications", "notifications"
        params: dict[str, object] = {"limit": PAGE}
    else:
        method, key = "app.bsky.feed.getAuthorFeed", "feed"
        params = {"actor": settings.actor, "limit": PAGE, "filter": "posts_with_replies"}

    scan = InteractionScan()
    seen = set(walk.seen_cursors)
    for _ in range(max_pages):
        if walk.cursor:
            params["cursor"] = walk.cursor
        scan.pages += 1
        try:
            page = await client.xrpc(method, params, authed=inbound)
        except httpx.HTTPStatusError as exc:
            if walk.cursor and _rejected_cursor(exc):
                scan.outcome = "invalid_cursor"
                break
            raise
        items = page.get(key)
        if not isinstance(items, list):
            raise ValueError(f"Bluesky returned an invalid {key} page")

        for item in items:
            raw_time = item.get("indexedAt") if inbound else _feed_time(item)
            when = _timestamp(raw_time)
            if when is None:
                continue
            walk.oldest = min(walk.oldest or when, when)
            walk.newest = max(walk.newest or when, when)
            if walk.stop_at and when < walk.stop_at:
                continue
            # Include equal timestamps, including ties on the next page.
            if inbound:
                _inbound_row(scan, item, raw_time)
            else:
                _outbound_rows(scan, item, raw_time)

        if walk.stop_at and walk.oldest:
            # The light check keeps its one-page fast path after seeing the
            # last timestamp. The scheduled scan can continue across pages
            # to catch boundary ties for the durable history.
            if walk.oldest < walk.stop_at or (light and walk.oldest == walk.stop_at):
                scan.outcome = "boundary"
                break
        cursor = page.get("cursor")
        if cursor is None or cursor == "":
            scan.outcome = "gap" if walk.stop_at and walk.oldest and walk.oldest > walk.stop_at else "end"
            break
        if not isinstance(cursor, str) or cursor in seen:
            scan.outcome = "invalid_cursor"
            break
        seen.add(cursor)
        walk.seen_cursors.append(cursor)
        walk.cursor = cursor
    return scan


def _cover(intervals: list, start: str, end: str) -> list[tuple[str, str]]:
    """Coalesce overlapping observations while keeping retention gaps visible."""
    merged = []
    for left, right in sorted([*map(tuple, intervals), (start, end)]):
        if merged and left <= merged[-1][1]:
            previous_left, previous_right = merged.pop()
            left, right = previous_left, max(previous_right, right)
        merged.append((left, right))
    return merged


async def _collect_stream(client: BlueskyClient, direction: str, *, max_pages: int,
                          full: bool = False, light: bool = False) -> InteractionScan:
    marker_key = NOTIFICATIONS_CHECKED_KEY if light else (
        INBOUND_SYNCED_KEY if direction == "inbound" else OUTBOUND_SYNCED_KEY
    )
    coverage_key = f"{marker_key}_coverage"
    previous = await store.get_meta(coverage_key)
    coverage = json.loads(previous) if previous else {"intervals": []}
    if light:
        # Pin the legacy scheduled watermark before we append anything to its
        # inbound stream. The light check has its own recent-only marker.
        await store.initialize_interaction_marker(INBOUND_SYNCED_KEY, "inbound")
        marker = await store.get_meta(marker_key)
    else:
        marker = await store.initialize_interaction_marker(marker_key, direction)
    pending = coverage.get("pending")
    if pending and (not full or pending["stop_at"] is None):
        walk = _Walk(**pending)
    else:
        walk = _Walk(stop_at=None if full else _timestamp(marker))

    scan = await _read_stream(
        client, inbound=direction == "inbound", max_pages=max_pages, walk=walk, light=light,
    )
    current = _timestamp(marker)
    new_marker = None
    finished = scan.outcome in {"boundary", "end", "gap"}
    if walk.newest and (current is None or walk.newest > current):
        if finished or (light and scan.outcome == "capped"):
            new_marker = walk.newest
    if finished and walk.oldest and walk.newest:
        start = walk.stop_at if scan.outcome == "boundary" else walk.oldest
        if start <= walk.newest:
            coverage["intervals"] = _cover(coverage["intervals"], start, walk.newest)
    coverage["outcome"] = scan.outcome
    coverage["pending"] = asdict(walk) if scan.outcome == "capped" and not light else None
    scan.stored = await store.publish_interaction_scan(
        scan.rows, scan.authors, marker_key=marker_key, marker=new_marker,
        coverage_key=coverage_key, previous_coverage=previous, coverage=json.dumps(coverage),
    )
    return scan


async def collect_recent_notifications(client: BlueskyClient) -> InteractionScan:
    return await _collect_stream(
        client, "inbound", max_pages=settings.notification_check_max_pages, light=True,
    )


async def sync(client: BlueskyClient | None = None, *,
               max_pages: int | None = None, full: bool = False) -> dict:
    owns_client = client is None
    client = client or BlueskyClient()
    run_id = await store.start_run("interactions")
    max_pages = max_pages if max_pages is not None else settings.interaction_max_pages

    if not await authenticator.token():
        # An unauthenticated install can still score attention scarcity.
        scored = await store.score_relationships()
        await store.commit()
        await store.finish_run(
            run_id, status="ok", completed=1, api_calls=0,
            error="no Bluesky session; notifications need auth",
        )
        if owns_client:
            await client.aclose()
        return {"status": "ok", "kind": "interactions", "stored": 0,
                "skipped": "not authenticated", "api_calls": 0,
                "with_attention": scored.get("with_attention", 0)}

    try:
        registry.progress("interactions", 0, 2, "sources", "notifications")
        inbound = await _collect_stream(client, "inbound", max_pages=max_pages, full=full)
        registry.progress("interactions", 1, 2, "sources", "my own feed")
        outbound = await _collect_stream(client, "outbound", max_pages=max_pages, full=full)
        await store.score_relationships()
        await store.commit()
    except Exception as exc:  # noqa: BLE001
        await store.finish_run(run_id, status="failed", error=str(exc), api_calls=client.calls)
        log.exception("interaction sync failed")
        raise
    finally:
        if owns_client:
            await client.aclose()

    outcomes = {"inbound": inbound.outcome, "outbound": outbound.outcome}
    incomplete = [f"{stream}: {outcome}" for stream, outcome in outcomes.items()
                  if outcome in {"capped", "invalid_cursor", "gap"}]
    status = "partial" if incomplete else "ok"
    stored, pages = inbound.stored + outbound.stored, inbound.pages + outbound.pages
    await store.finish_run(
        run_id, status=status, completed=not incomplete, actors_seen=stored,
        pages_fetched=pages, api_calls=client.calls, error=", ".join(incomplete) or None,
    )
    return {"status": status, "kind": "interactions", "stored": stored,
            "inbound": len(inbound.rows), "outbound": len(outbound.rows),
            "pages": pages, "api_calls": client.calls, "coverage": outcomes}
