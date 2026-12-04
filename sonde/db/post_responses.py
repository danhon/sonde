"""Captured responses to posts owned by the operator."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

from sonde.config import settings
from sonde.db import store

_DID = re.compile(r"did:[a-z0-9]+:[a-zA-Z0-9._:%-]+")
RECORD_KEY = re.compile(r"[a-zA-Z0-9._~:-]{1,512}")

ORDERS = {
    "people": "ranked.people DESC, ranked.total DESC, ranked.latest DESC",
    "total": "ranked.total DESC, ranked.people DESC, ranked.latest DESC",
    "replies": "ranked.replies DESC, ranked.people DESC, ranked.latest DESC",
    "latest": "ranked.latest DESC, ranked.people DESC, ranked.total DESC",
    "historical": "ranked.unconfirmed DESC, ranked.latest_unconfirmed DESC, ranked.people DESC",
}
RESPONDER_ORDERS = {
    "total": "p.total DESC, p.latest DESC, p.did ASC",
    "latest": "p.latest DESC, p.total DESC, p.did ASC",
    "profile": "COALESCE(NULLIF(p.handle, ''), p.did) COLLATE NOCASE, p.did ASC",
}
KINDS = ("likes", "reposts", "replies", "quotes")

# The old collector stored the notification's subject and conversation root.
# Neither establishes a reply's parent. Keep those matches as historical
# evidence while letting a captured parent determine the post it belongs to.
# The two branches can each use the index on their target column.
def visible_capture_ctes(*, exact: bool = False) -> str:
    target = "= :uri" if exact else "GLOB :pattern"
    return f"""matches AS (
        SELECT id, subject, did, kind, occurred_at, kind = 'reply' AS unconfirmed
          FROM interactions
         WHERE direction = 'inbound' AND kind IN ('like', 'repost', 'reply', 'quote')
           AND (kind != 'reply' OR reply_parent IS NULL)
           AND subject {target}
        UNION ALL
        SELECT id, reply_parent, did, kind, occurred_at, 0
          FROM interactions
         WHERE direction = 'inbound' AND kind = 'reply' AND reply_parent IS NOT NULL
           AND reply_parent {target}
    ), visible AS (
        SELECT m.id, m.subject, m.did, m.kind, julianday(m.occurred_at) AS moment, m.unconfirmed,
               CASE fs.is_current WHEN 1 THEN 'current' WHEN 0 THEN 'former'
                   ELSE CASE WHEN a.did IS NULL THEN 'unknown' ELSE 'other' END
               END AS audience
          FROM matches m
          LEFT JOIN follower_state fs ON fs.did = m.did
          LEFT JOIN actors a ON a.did = m.did
         WHERE fs.ignored_at IS NULL
           AND (NOT :hide_private OR COALESCE(a.labels, '') NOT LIKE '%no-unauthenticated%')
    )"""

RECORD_KEY_SQL = """length(substr(subject, :rkey_start)) BETWEEN 1 AND 512
                    AND substr(subject, :rkey_start) NOT IN ('.', '..')
                    AND substr(subject, :rkey_start) NOT GLOB '*[^A-Za-z0-9._~:-]*'"""

_WINDOW = """moment IS NOT NULL AND moment <= julianday(:now)
             AND (:since IS NULL OR moment >= julianday(:since))"""

_COUNTS = """COUNT(*) AS total,
             COUNT(*) FILTER (WHERE kind = 'like') AS likes,
             COUNT(*) FILTER (WHERE kind = 'repost') AS reposts,
             COUNT(*) FILTER (WHERE kind = 'reply') AS replies,
             COUNT(*) FILTER (WHERE kind = 'quote') AS quotes"""

_ROLLUP = """COUNT(*) AS people,
             COALESCE(SUM(total), 0) AS total,
             COALESCE(SUM(likes), 0) AS likes,
             COALESCE(SUM(reposts), 0) AS reposts,
             COALESCE(SUM(replies), 0) AS replies,
             COALESCE(SUM(quotes), 0) AS quotes,
             COUNT(*) FILTER (WHERE audience = 'current') AS current_followers,
             COUNT(*) FILTER (WHERE audience = 'former') AS former_followers,
             COUNT(*) FILTER (WHERE audience = 'other') AS other_people,
             COUNT(*) FILTER (WHERE audience = 'unknown') AS unknown_people,
             MAX(latest) AS latest"""


async def operator_did() -> str | None:
    """Use Sonde's resolved subject, with a DID-valued actor as a fallback."""
    resolved = await store.subject_did()
    return next((did for did in (resolved, settings.actor)
                 if did and _DID.fullmatch(did)), None)


def post_prefix(did: str) -> str:
    return f"at://{did}/app.bsky.feed.post/"


def _window_params(now: datetime, days: int | None) -> dict:
    return {
        "hide_private": settings.respect_no_unauthenticated,
        "now": now.isoformat(),
        "since": (now - timedelta(days=days)).isoformat() if days is not None else None,
    }


async def report(
    did: str, *, now: datetime, days: int | None, order: str, limit: int, offset: int,
) -> tuple[dict, list[dict], dict[str, int]]:
    """Read the totals, ranked page, and daily counts from one snapshot."""
    prefix = post_prefix(did)
    rank = ORDERS[order]
    eligibility = "unconfirmed > 0" if order == "historical" else "total > 0"
    db = await store._db()
    async with db.execute(
        f"""WITH {visible_capture_ctes()}, selected AS MATERIALIZED (
                 SELECT subject, did, kind, moment, unconfirmed, audience
                   FROM visible WHERE {_WINDOW} AND {RECORD_KEY_SQL}
             ), grouped_posts AS (
                 SELECT subject,
                        COUNT(DISTINCT did) FILTER (WHERE NOT unconfirmed) AS people,
                        COUNT(*) FILTER (WHERE NOT unconfirmed) AS total,
                        COUNT(*) FILTER (WHERE kind = 'like') AS likes,
                        COUNT(*) FILTER (WHERE kind = 'repost') AS reposts,
                        COUNT(*) FILTER (WHERE kind = 'reply' AND NOT unconfirmed) AS replies,
                        COUNT(*) FILTER (WHERE kind = 'quote') AS quotes,
                        COUNT(DISTINCT did) FILTER (WHERE NOT unconfirmed AND audience = 'current') AS current_followers,
                        COUNT(DISTINCT did) FILTER (WHERE NOT unconfirmed AND audience = 'former') AS former_followers,
                        COUNT(DISTINCT did) FILTER (WHERE NOT unconfirmed AND audience = 'other') AS other_people,
                        COUNT(DISTINCT did) FILTER (WHERE NOT unconfirmed AND audience = 'unknown') AS unknown_people,
                        MAX(moment) FILTER (WHERE NOT unconfirmed) AS latest,
                        COUNT(*) FILTER (WHERE unconfirmed) AS unconfirmed,
                        MAX(moment) FILTER (WHERE unconfirmed) AS latest_unconfirmed
                   FROM selected GROUP BY subject
             ), ranked AS (
                 SELECT * FROM grouped_posts ranked WHERE {eligibility}
                  ORDER BY {rank}, ranked.subject ASC LIMIT :limit OFFSET :offset
             ), totals AS (
                 SELECT COUNT(DISTINCT subject) AS post_count,
                        COUNT(DISTINCT did) AS responder_count, {_COUNTS},
                        date(MIN(moment)) AS first_day, date(MAX(moment)) AS last_day
                   FROM selected WHERE NOT unconfirmed
             ), daily AS (
                 SELECT date(moment) AS day, COUNT(*) AS n
                   FROM selected WHERE NOT unconfirmed GROUP BY day
             )
             SELECT totals.*,
                    (SELECT COUNT(*) FROM selected WHERE unconfirmed) AS unconfirmed,
                    (SELECT COUNT(DISTINCT subject) FROM selected WHERE unconfirmed) AS historical_posts,
                    (SELECT json_group_object(day, n) FROM daily) AS daily_counts,
                    ranked.subject, substr(ranked.subject, :rkey_start) AS rkey,
                    strftime('%Y-%m-%dT%H:%M:%fZ', ranked.latest) AS latest_at,
                    ranked.total AS post_total, ranked.people AS post_people,
                    ranked.likes AS post_likes, ranked.replies AS post_replies,
                    ranked.reposts AS post_reposts, ranked.quotes AS post_quotes,
                    ranked.current_followers, ranked.former_followers, ranked.other_people, ranked.unknown_people,
                    ranked.unconfirmed AS post_unconfirmed,
                    date(ranked.latest_unconfirmed) AS last_unconfirmed_day,
                    p.text AS preview, p.uri IS NOT NULL AS preview_cached
               FROM totals LEFT JOIN ranked ON true
               LEFT JOIN post_previews p ON p.uri = ranked.subject
              ORDER BY {rank}, ranked.subject ASC""",
        {**_window_params(now, days), "pattern": prefix + "*", "rkey_start": len(prefix) + 1,
         "limit": limit, "offset": offset},
    ) as cur:
        rows = await cur.fetchall()

    row = rows[0]
    summary = {"posts": row["post_count"], "people": row["responder_count"],
               **{field: row[field] for field in ("total", *KINDS, "unconfirmed", "historical_posts", "first_day", "last_day")}}
    posts = [
        {**{field: item[field] for field in ("subject", "rkey", "latest_at", "preview", "preview_cached",
                                             "current_followers", "former_followers", "other_people",
                                             "unknown_people", "last_unconfirmed_day")},
         **{field: item[f"post_{field}"] for field in ("total", "people", "unconfirmed", *KINDS)}}
        for item in rows if item["subject"] is not None
    ]
    return summary, posts, json.loads(row["daily_counts"])


async def detail(
    uri: str, *, now: datetime, days: int | None, limit: int, offset: int,
    audience: str, kind: str, order: str,
) -> tuple[dict | None, list[dict], int]:
    sort = RESPONDER_ORDERS[order]
    kind_filter = f"AND {kind} > 0" if kind in KINDS else ""
    # Include a post known from older visible captures or the preview cache
    # even when the chosen window has no confirmed responses for it.
    db = await store._db()
    async with db.execute(
        f"""WITH {visible_capture_ctes(exact=True)}, selected AS MATERIALIZED (
                 SELECT * FROM visible WHERE {_WINDOW}
             ), by_person AS (
                 SELECT did, audience, {_COUNTS}, MAX(moment) AS latest
                   FROM selected WHERE NOT unconfirmed GROUP BY did
             ), post AS (SELECT {_ROLLUP} FROM by_person), matched AS (
                 SELECT bp.*, a.handle, a.display_name
                   FROM by_person bp LEFT JOIN actors a ON a.did = bp.did
                  WHERE (:audience = 'all' OR audience = :audience) {kind_filter}
             ), page AS (
                 SELECT * FROM matched p ORDER BY {sort} LIMIT :limit OFFSET :offset
             )
             SELECT post.*, preview.text AS preview, preview.uri IS NOT NULL AS preview_cached,
                    strftime('%Y-%m-%dT%H:%M:%fZ', post.latest) AS latest_at,
                    (SELECT COUNT(*) FROM selected WHERE unconfirmed) AS unconfirmed,
                    (SELECT COUNT(*) FROM matched) AS matched_people,
                    p.did, p.audience, p.handle, p.display_name,
                    p.total AS person_total, p.likes AS person_likes,
                    p.reposts AS person_reposts, p.replies AS person_replies,
                    p.quotes AS person_quotes,
                    strftime('%Y-%m-%dT%H:%M:%fZ', p.latest) AS last_response_at
               FROM post
               LEFT JOIN post_previews preview ON preview.uri = :uri
               LEFT JOIN page p ON true
              WHERE preview.uri IS NOT NULL OR EXISTS (SELECT 1 FROM visible)
              ORDER BY {sort}""",
        {**_window_params(now, days), "uri": uri, "audience": audience,
         "limit": limit, "offset": offset},
    ) as cur:
        rows = await cur.fetchall()
    if not rows:
        return None, [], 0

    counts = ("total", *KINDS)
    fields = ("people", "current_followers", "former_followers", "other_people",
              "unknown_people", "latest_at", "preview", "preview_cached", "unconfirmed", *counts)
    people = [
        {**{field: row[field] for field in ("did", "audience", "handle", "display_name", "last_response_at")},
         **{field: row[f"person_{field}"] for field in counts}}
        for row in rows if row["did"] is not None
    ]
    return {name: rows[0][name] for name in fields}, people, rows[0]["matched_people"]


async def coverage_intervals() -> list[tuple[datetime, datetime]]:
    """Use observed scan intervals only, leaving retention gaps and older rows explicit."""
    db = await store._db()
    async with db.execute(
        """SELECT json_extract(value, '$.intervals') FROM meta
            WHERE key IN ('interactions_inbound_synced_to_coverage', 'notifications_checked_to_coverage')
              AND json_valid(value)""",
    ) as cur:
        streams = await cur.fetchall()

    intervals = []
    for stream in streams:
        saved = json.loads(stream[0] or "[]")
        if not isinstance(saved, list):
            continue
        for pair in saved:
            if not isinstance(pair, list) or len(pair) != 2:
                continue
            try:
                left, right = (datetime.fromisoformat(value) for value in pair)
                if left.tzinfo and right.tzinfo and left <= right:
                    intervals.append((left.astimezone(timezone.utc), right.astimezone(timezone.utc)))
            except (TypeError, ValueError, OverflowError):
                continue
    merged = []
    for left, right in sorted(intervals):
        if merged and left <= merged[-1][1]:
            previous_left, previous_right = merged.pop()
            left, right = previous_left, max(previous_right, right)
        merged.append((left, right))
    return merged
