"""Rank visible accounts from named paths and captured reply exchanges."""

import json
from datetime import datetime, timedelta, timezone

from sonde.db import store

REPLY_DAYS = 180
REPLY_BONUS = 12

# Materialize profiles, connections and inbound activity so the summary and
# row explanations reuse those results on a populated database.
_EVIDENCE = """
WITH visible AS MATERIALIZED (
    SELECT a.did, a.handle, a.display_name, a.description,
           COALESCE(fs.is_current, 0) AS is_current, mf.did IS NOT NULL AS followed
    FROM actors a
    LEFT JOIN follower_state fs USING (did)
    LEFT JOIN my_follows mf USING (did)
    WHERE fs.ignored_at IS NULL AND a.unservable_since IS NULL
      AND lower(trim(a.handle)) NOT IN ('', 'handle.invalid')
      AND a.did IS NOT (SELECT value FROM meta WHERE key = 'subject_did')
      AND a.did <> :actor AND a.handle <> :actor COLLATE NOCASE
      AND (NOT :hide_private OR COALESCE(a.labels, '') NOT LIKE '%no-unauthenticated%')
), sources AS MATERIALIZED (
    SELECT did, handle FROM visible WHERE followed
), candidates AS MATERIALIZED (
    SELECT did AS candidate_did, handle, display_name, description, is_current
    FROM visible WHERE NOT followed
), connections AS MATERIALIZED (
    SELECT e.did, e.source_did, (c.is_current AND e.sampled) AS sampled, e.named
    FROM shared_connection_evidence e JOIN candidates c ON c.candidate_did = e.did
    WHERE e.source_did IN (SELECT did FROM sources)
      AND (e.named OR c.is_current)
), source_circles AS (
    SELECT m.did AS source_did, MAX(g.slug = :circle) AS in_first,
           MAX(g.slug = :crossover) AS in_second,
           json_group_array(json_object('slug', g.slug, 'name', g.name)) AS circles
    FROM group_members m JOIN groups g ON g.id = m.group_id
    JOIN sources s ON s.did = m.did
    WHERE m.confirmed = 1 AND g.archived_at IS NULL
    GROUP BY m.did
), graph AS (
    SELECT p.did, COUNT(*) AS shared_count, MAX(g.in_first) AS in_first,
           MAX(g.in_first AND NOT g.in_second) AS first_only,
           MAX(g.in_second AND NOT g.in_first) AS second_only
    FROM connections p LEFT JOIN source_circles g USING (source_did)
    GROUP BY p.did
), inbound AS MATERIALIZED (
    SELECT i.did, i.uri, i.subject, i.thread, i.kind, i.occurred_at
    FROM interactions i JOIN candidates c ON c.candidate_did = i.did
    WHERE i.direction = 'inbound' AND i.kind IN ('reply', 'quote')
      AND i.occurred_at >= :cutoff AND i.uri IS NOT NULL
), inbound_counts AS (
    SELECT did, SUM(kind = 'reply') AS replies, SUM(kind = 'quote') AS quotes
    FROM inbound GROUP BY did
), exchanges AS (
    SELECT i.did, COUNT(DISTINCT i.thread) AS reciprocal_threads,
           MAX(MAX(i.occurred_at, o.occurred_at)) AS latest_exchange
    FROM inbound i JOIN interactions o ON o.did = i.did AND o.thread = i.thread
    WHERE i.kind = 'reply' AND o.direction = 'outbound' AND o.kind = 'reply'
      AND o.occurred_at >= :cutoff AND o.uri IS NOT NULL
      AND (o.subject = i.uri OR i.subject = o.uri)
    GROUP BY i.did
), matching AS (
    SELECT c.*, COALESCE(g.shared_count, 0) AS shared_count,
           COALESCE(x.reciprocal_threads, 0) AS reciprocal_threads, x.latest_exchange,
           COALESCE(i.replies, 0) AS replies, COALESCE(i.quotes, 0) AS quotes
    FROM candidates c
    LEFT JOIN graph g ON g.did = c.candidate_did
    LEFT JOIN exchanges x ON x.did = c.candidate_did
    LEFT JOIN inbound_counts i ON i.did = c.candidate_did
    WHERE NOT :unavailable
      AND (g.shared_count >= 2 OR x.reciprocal_threads > 0)
      AND (:circle IS NULL OR g.in_first)
      AND (:crossover IS NULL OR (g.first_only AND g.second_only))
), coverage AS (
    SELECT COUNT(*) AS followed_sources,
           COUNT(CASE WHEN EXISTS (SELECT 1 FROM affinity_edges e WHERE e.source_did = s.did)
                      THEN 1 END) AS sample_sources
    FROM sources s
)
"""

_ORDERS = {
    "evidence": "(shared_count + :reply_bonus * (reciprocal_threads > 0)) DESC, "
                "shared_count DESC, reciprocal_threads DESC",
    "shared": "shared_count DESC, reciprocal_threads DESC",
    "recent": "latest_exchange DESC NULLS LAST, shared_count DESC",
}


async def read_page(*, actor: str, hide_private: bool, circle: str | None,
                    crossover: str | None, unavailable: bool, order: str,
                    limit: int, offset: int) -> dict:
    order_sql = f"{_ORDERS[order]}, handle COLLATE NOCASE, candidate_did"
    cutoff = datetime.now(timezone.utc) - timedelta(days=REPLY_DAYS)
    db = await store._db()
    # Eligibility, count, result page and explanations use one database snapshot.
    # Assemble the named evidence only for the results on this page.
    sql = _EVIDENCE + f""", page AS (
        SELECT * FROM matching ORDER BY {order_sql} LIMIT :limit OFFSET :offset
    ), paths AS (
        SELECT c.did, json_group_array(json_object(
                   'did', s.did, 'handle', s.handle, 'sampled', c.sampled, 'named', c.named,
                   'circles', json(COALESCE(g.circles, '[]')))) AS evidence
        FROM page p JOIN connections c ON c.did = p.candidate_did
        JOIN sources s ON s.did = c.source_did
        LEFT JOIN source_circles g ON g.source_did = c.source_did
        GROUP BY c.did
    )
    SELECT t.total, coverage.*, p.*, paths.evidence
    FROM (SELECT COUNT(*) AS total FROM matching) t CROSS JOIN coverage
    LEFT JOIN page p ON true LEFT JOIN paths ON paths.did = p.candidate_did
    ORDER BY {order_sql}
    """
    async with db.execute(sql, {
        "actor": actor, "hide_private": hide_private, "circle": circle,
        "crossover": crossover, "unavailable": unavailable, "cutoff": cutoff.isoformat(),
        "reply_bonus": REPLY_BONUS,
        "limit": limit, "offset": offset,
    }) as cur:
        results = await cur.fetchall()

    first = results[0]
    rows = []
    selected_circles = [slug for slug in (circle, crossover) if slug]
    for result in results:
        if result["candidate_did"] is None:
            break
        paths = json.loads(result["evidence"] or "[]")
        for path in paths:
            path["circles"].sort(key=lambda group: (group["name"].casefold(), group["slug"]))
        rows.append({
            "did": result["candidate_did"], "handle": result["handle"],
            "display_name": result["display_name"], "description": result["description"],
            "is_current": result["is_current"], "is_mutual": False,
            "shared_count": result["shared_count"], "sources": _ordered_paths(paths, selected_circles),
            "reciprocal_threads": result["reciprocal_threads"],
            "latest_exchange": result["latest_exchange"],
            "replies": result["replies"], "quotes": result["quotes"],
        })
    return {"rows": rows, "total": first["total"], "coverage": {
        "followed_sources": first["followed_sources"], "sample_sources": first["sample_sources"],
    }}


def _ordered_paths(paths: list[dict], selected_circles: list[str]) -> list[dict]:
    """Move one path for each selected circle ahead of the collapsed paths."""
    remaining = sorted(paths, key=lambda path: (
        not path["circles"], path["handle"].casefold(), path["did"],
    ))
    selected = set(selected_circles)
    supporting = []
    for slug in selected_circles:
        for index, path in enumerate(remaining):
            memberships = {group["slug"] for group in path["circles"]}
            if memberships & selected == {slug}:
                supporting.append(remaining.pop(index))
                break
    return supporting + remaining
