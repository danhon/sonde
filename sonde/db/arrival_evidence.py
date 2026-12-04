"""Arrival evidence prototype, using the local capture and follower event log."""

from __future__ import annotations

from collections import defaultdict

from sonde.config import settings
from sonde.db import post_responses, store


async def compare_windows(did: str, days: int) -> dict:
    # The event log already omits the first import. A return after that import
    # is still an observed episode, even for an initially backfilled account.
    # follower_state has one follow record per person. Only use it for a
    # current episode when the record time fits its observed boundaries.
    prefix = post_responses.post_prefix(did)
    db = await store._db()
    async with db.execute(
        """WITH captures AS MATERIALIZED (
               SELECT i.id, i.did, i.kind, i.subject, julianday(i.occurred_at) AS moment
                 FROM interactions i
                 LEFT JOIN follower_state fs ON fs.did = i.did
                 LEFT JOIN actors a ON a.did = i.did
                WHERE i.direction = 'inbound'
                  AND i.kind IN ('like', 'repost', 'reply', 'quote')
                  AND i.subject GLOB :pattern
                  AND length(substr(i.subject, :key_start)) BETWEEN 1 AND 512
                  AND substr(i.subject, :key_start) NOT IN ('.', '..')
                  AND substr(i.subject, :key_start) NOT GLOB '*[^A-Za-z0-9._~:-]*'
                  AND fs.ignored_at IS NULL
                  AND (NOT :hide_private
                       OR COALESCE(a.labels, '') NOT LIKE '%no-unauthenticated%')
           ), coverage AS (
               SELECT MIN(moment) AS first, MAX(moment) AS last FROM captures
           ), episodes AS (
               SELECT e.id, e.did, a.handle, fs.is_current, fs.backfilled,
                      julianday(e.detected_at) AS detected,
                      julianday(fs.followed_at) AS followed,
                      LEAD(julianday(e.detected_at)) OVER per_person AS previous_arrival,
                      ROW_NUMBER() OVER per_person AS newest_first,
                      (SELECT MAX(julianday(d.detected_at))
                         FROM follow_events d
                        WHERE d.did = e.did AND d.event = 'departed'
                          AND julianday(d.detected_at) <= julianday(e.detected_at)
                      ) AS previous_departure
                 FROM follow_events e
                 JOIN follower_state fs ON fs.did = e.did
                 JOIN actors a ON a.did = e.did
                WHERE e.event IN ('followed', 'returned')
                  AND julianday(e.detected_at) IS NOT NULL
                  AND fs.ignored_at IS NULL
                  AND (NOT :hide_private
                       OR COALESCE(a.labels, '') NOT LIKE '%no-unauthenticated%')
               WINDOW per_person AS (
                   PARTITION BY e.did ORDER BY julianday(e.detected_at) DESC, e.id DESC
               )
           ), classified AS (
               SELECT *,
                      CASE WHEN newest_first = 1 AND is_current = 1 AND followed <= detected
                             AND (previous_arrival IS NULL OR followed > previous_arrival)
                             AND (followed > previous_departure
                                  OR (previous_departure IS NULL
                                      AND previous_arrival IS NULL AND backfilled = 0))
                           THEN followed END AS exact
                 FROM episodes
           ), eligible AS (
               SELECT classified.*, COALESCE(exact, detected) AS anchor
                 FROM classified, coverage
                WHERE COALESCE(exact, detected) BETWEEN first + 2 * :days AND last
           )
           SELECT datetime(coverage.first) AS capture_start, datetime(coverage.last) AS capture_end,
                  (SELECT COUNT(*) FROM episodes) AS arrivals_total,
                  e.id AS episode, e.did, e.handle, e.exact IS NOT NULL AS is_exact,
                  datetime(e.anchor) AS arrival_at, i.subject, i.kind,
                  datetime(i.moment) AS response_at,
                  i.moment >= e.anchor - :days AS near,
                  CAST(ROUND((e.anchor - i.moment) * 1440) AS INTEGER) AS minutes
             FROM coverage
             LEFT JOIN eligible e ON true
             LEFT JOIN captures i ON i.did = e.did
                 AND i.moment >= e.anchor - 2 * :days
                 AND i.moment < e.anchor
            ORDER BY e.anchor DESC, e.id DESC, i.moment DESC, i.id DESC""",
        {
            "pattern": prefix + "*", "key_start": len(prefix) + 1, "days": days,
            "hide_private": settings.respect_no_unauthenticated,
        },
    ) as cur:
        rows = await cur.fetchall()

    arrivals = {}
    near = set()
    prior = set()
    by_post = defaultdict(lambda: {"near": {}, "prior": {}})
    examples = {}
    for row in rows:
        episode = row["episode"]
        if episode is None:
            continue
        arrivals[episode] = row
        if row["subject"] is None:
            continue
        if row["near"]:
            near.add(episode)
            by_post[row["subject"]]["near"].setdefault(episode, row)
            examples.setdefault(row["did"], row)
        else:
            prior.add(episode)
            by_post[row["subject"]]["prior"].setdefault(episode, row)

    posts = []
    for uri, cohorts in by_post.items():
        if cohorts["near"]:
            posts.append({
                "uri": uri, "rkey": uri[len(prefix):],
                "near": len(cohorts["near"]), "prior": len(cohorts["prior"]),
                "example": next(iter(cohorts["near"].values())),
            })
    posts.sort(key=lambda row: (-row["near"], row["uri"]))
    cohort_dates = [row["arrival_at"] for row in arrivals.values()]
    return {
        "capture_start": rows[0]["capture_start"], "capture_end": rows[0]["capture_end"],
        "arrivals_total": rows[0]["arrivals_total"],
        "eligible": len(arrivals), "people": len({row["did"] for row in arrivals.values()}),
        "exact": sum(row["is_exact"] for row in arrivals.values()),
        "cohort_start": min(cohort_dates, default=None),
        "cohort_end": max(cohort_dates, default=None),
        "near": len(near), "prior": len(prior), "both": len(near & prior),
        "posts_total": len(posts), "posts": posts[:25],
        "examples": list(examples.values())[:6],
    }
