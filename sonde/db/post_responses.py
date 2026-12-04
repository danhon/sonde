"""Captured responses to posts owned by the operator."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from sonde.config import settings
from sonde.db import store

_DID = re.compile(r"did:[a-z0-9]+:[a-zA-Z0-9._:%-]+")
RECORD_KEY = re.compile(r"[a-zA-Z0-9._~:-]{1,512}")

ORDERS = {
    "people": "people DESC, total DESC, latest DESC",
    "total": "total DESC, people DESC, latest DESC",
    "replies": "replies DESC, people DESC, latest DESC",
    "latest": "latest DESC, people DESC, total DESC",
}

_VISIBLE = """SELECT i.subject, i.did, i.kind, julianday(i.occurred_at) AS moment,
                     CASE fs.is_current
                         WHEN 1 THEN 'current'
                         WHEN 0 THEN 'former'
                         ELSE CASE WHEN a.did IS NULL THEN 'unknown' ELSE 'other' END
                     END AS audience
                FROM interactions i
                LEFT JOIN follower_state fs ON fs.did = i.did
                LEFT JOIN actors a ON a.did = i.did
               WHERE i.direction = 'inbound'
                 AND i.kind IN ('like', 'repost', 'reply', 'quote')
                 AND fs.ignored_at IS NULL
                 AND (NOT :hide_private
                      OR COALESCE(a.labels, '') NOT LIKE '%no-unauthenticated%')
"""

_BY_PERSON = """SELECT subject, did, audience, COUNT(*) AS total,
                       COUNT(*) FILTER (WHERE kind = 'like') AS likes,
                       COUNT(*) FILTER (WHERE kind = 'repost') AS reposts,
                       COUNT(*) FILTER (WHERE kind = 'reply') AS replies,
                       COUNT(*) FILTER (WHERE kind = 'quote') AS quotes,
                       MAX(moment) AS latest
                  FROM visible
                 WHERE :since IS NULL OR moment >= julianday(:since)
                 GROUP BY subject, did
"""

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
             MAX(latest) AS latest
"""


async def operator_did() -> str | None:
    """Use Sonde's resolved subject, with a DID-valued actor as a fallback."""
    resolved = await store.subject_did()
    return next((did for did in (resolved, settings.actor)
                 if did and _DID.fullmatch(did)), None)


def post_prefix(did: str) -> str:
    return f"at://{did}/app.bsky.feed.post/"


def _window_start(days: int | None) -> str | None:
    if days is None:
        return None
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


async def ranked(
    did: str, *, days: int | None, order: str, limit: int, offset: int,
) -> list[dict]:
    prefix = post_prefix(did)
    rank = ORDERS.get(order, ORDERS["people"])
    db = await store._db()
    async with db.execute(
        f"""WITH visible AS (
                 {_VISIBLE}
                 AND i.subject GLOB :pattern
                 AND length(substr(i.subject, :rkey_start)) BETWEEN 1 AND 512
                 AND substr(i.subject, :rkey_start) NOT IN ('.', '..')
                 AND substr(i.subject, :rkey_start) NOT GLOB '*[^A-Za-z0-9._~:-]*'
             ), by_person AS ({_BY_PERSON}), posts AS (
                 SELECT subject, {_ROLLUP}
                   FROM by_person GROUP BY subject
             )
             SELECT posts.*, substr(subject, :rkey_start) AS rkey,
                    strftime('%Y-%m-%dT%H:%M:%fZ', latest) AS latest_at,
                    p.text AS preview
               FROM posts LEFT JOIN post_previews p ON p.uri = subject
              ORDER BY {rank}, subject ASC
              LIMIT :limit OFFSET :offset""",
        {
            "pattern": prefix + "*", "rkey_start": len(prefix) + 1,
            "hide_private": settings.respect_no_unauthenticated,
            "since": _window_start(days), "limit": limit, "offset": offset,
        },
    ) as cur:
        return [dict(row) for row in await cur.fetchall()]


async def detail(
    uri: str, *, days: int | None, limit: int, offset: int,
) -> tuple[dict | None, list[dict]]:
    # One statement keeps the summary and page on the same snapshot. A cached
    # post or a visible response outside the window can explain an empty page.
    db = await store._db()
    async with db.execute(
        f"""WITH visible AS ({_VISIBLE} AND i.subject = :uri),
             by_person AS ({_BY_PERSON}),
             post AS (SELECT {_ROLLUP} FROM by_person),
             page AS (
                 SELECT * FROM by_person
                  ORDER BY total DESC, latest DESC, did ASC
                  LIMIT :limit OFFSET :offset
             )
             SELECT post.*, strftime('%Y-%m-%dT%H:%M:%fZ', post.latest) AS latest_at,
                    preview.text AS preview,
                    page.did, page.audience, a.handle, a.display_name,
                    page.total AS person_total, page.likes AS person_likes,
                    page.reposts AS person_reposts, page.replies AS person_replies,
                    page.quotes AS person_quotes
               FROM post
               LEFT JOIN post_previews preview ON preview.uri = :uri
               LEFT JOIN page ON true
               LEFT JOIN actors a ON a.did = page.did
              WHERE preview.uri IS NOT NULL OR EXISTS (SELECT 1 FROM visible)
              ORDER BY page.total DESC, page.latest DESC, page.did ASC""",
        {"uri": uri, "hide_private": settings.respect_no_unauthenticated,
         "since": _window_start(days), "limit": limit, "offset": offset},
    ) as cur:
        rows = await cur.fetchall()
    if not rows:
        return None, []

    counts = ("total", "likes", "reposts", "replies", "quotes")
    fields = ("people", "current_followers", "former_followers", "other_people",
              "unknown_people", "latest_at", "preview", *counts)
    post = {name: rows[0][name] for name in fields}
    people = [
        {
            "did": row["did"], "audience": row["audience"],
            "handle": row["handle"], "display_name": row["display_name"],
            **{name: row[f"person_{name}"] for name in counts},
        }
        for row in rows if row["did"] is not None
    ]
    return post, people
