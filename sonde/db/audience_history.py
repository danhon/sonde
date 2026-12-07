"""Audience History prototype, using saved observations to compare two dates."""

from sonde.config import settings
from sonde.db import store

SORT_COLUMNS = {
    "person": "COALESCE(NULLIF(handle, ''), did) COLLATE NOCASE",
    "observed": "observed_at",
    "circles": "circles COLLATE NOCASE",
}


async def bounds() -> tuple[str, str] | None:
    db = await store.connect()
    async with db.execute("""
        SELECT MIN(DATE(first_seen_at)) AS earliest,
               COALESCE((SELECT MAX(DATE(day)) FROM daily_snapshots),
                        MAX(DATE(COALESCE(lost_at, last_seen_at)))) AS latest
          FROM follower_state
    """) as cursor:
        row = await cursor.fetchone()
    if row["earliest"]:
        return row["earliest"], max(row["earliest"], row["latest"] or row["earliest"])
    return None


async def compare(a: str, b: str, cohort: str, *, limit: int, offset: int,
                  order: str = "activity", direction: str = "desc") -> dict:
    """Replay membership; present-day profile and circle data are context only."""
    db = await store.connect()
    column = SORT_COLUMNS.get(order)
    arrow = "ASC" if direction == "asc" else "DESC"
    tie_break = "COALESCE(NULLIF(handle, ''), did) COLLATE NOCASE, did"
    order_by = (f"{column} {arrow} NULLS LAST, {tie_break}" if column
                else f"cycled_here DESC, activity_at DESC, {tie_break}")
    async with db.execute(f"""
        WITH cutoffs(point, stop_at) AS (
            VALUES ('a', julianday(:a, '+1 day')), ('b', julianday(:b, '+1 day'))
        ), transitions AS (
            SELECT did, event, julianday(detected_at) AS observed_at, id
              FROM follow_events
             WHERE event IN ('followed', 'returned', 'departed')
        ), ranked AS (
            SELECT point, did, event, observed_at,
                   ROW_NUMBER() OVER (PARTITION BY point, did ORDER BY observed_at DESC, id DESC) AS latest
              FROM transitions JOIN cutoffs ON observed_at < stop_at
        ), movements AS (
            SELECT did, SUM(event = 'departed') AS departures, SUM(event = 'returned') AS returns
              FROM transitions
             WHERE observed_at >= julianday(:a, '+1 day') AND observed_at < julianday(:b, '+1 day')
             GROUP BY did
        ), membership AS (
            SELECT fs.did, fs.first_seen_at, fs.backfilled,
                   later.event AS event_b, later.observed_at AS event_at,
                   COALESCE(earlier.event <> 'departed', 1)
                     AND julianday(fs.first_seen_at) < julianday(:a, '+1 day') AS in_a,
                   COALESCE(later.event <> 'departed', 1) AS in_b,
                   COALESCE(m.departures, 0) AS departures, COALESCE(m.returns, 0) AS returns
              FROM follower_state fs JOIN actors a USING (did)
         LEFT JOIN ranked earlier ON earlier.did = fs.did AND earlier.point = 'a' AND earlier.latest = 1
         LEFT JOIN ranked later ON later.did = fs.did AND later.point = 'b' AND later.latest = 1
         LEFT JOIN movements m ON m.did = fs.did
             WHERE julianday(fs.first_seen_at) < julianday(:b, '+1 day')
               AND fs.ignored_at IS NULL
               AND (:respect_opt_out = 0 OR COALESCE(a.labels, '') NOT LIKE '%no-unauthenticated%')
               AND a.did <> :actor AND a.handle COLLATE NOCASE IS NOT :actor
               AND a.did IS NOT (SELECT value FROM meta WHERE key = 'subject_did')
        ), cohorts AS (
            SELECT *, CASE WHEN in_a AND in_b THEN 'stayed'
                           WHEN in_a THEN 'gone' ELSE 'joined' END AS cohort
              FROM membership WHERE in_a OR in_b
        ), counts AS (
            SELECT COUNT(*) FILTER (WHERE cohort = 'joined') AS joined,
                   COUNT(*) FILTER (WHERE cohort = 'gone') AS gone,
                   COUNT(*) FILTER (WHERE cohort = 'stayed') AS stayed,
                   COUNT(*) FILTER (WHERE cohort = 'stayed' AND departures > 0 AND returns > 0) AS cycled
              FROM cohorts
        ), records AS (
            SELECT c.did, c.event_b, c.backfilled, c.departures, c.returns,
                   a.handle, a.display_name, a.avatar_url, a.verified_status,
                   (COALESCE(a.labels, '') LIKE '%no-unauthenticated%') AS is_private,
                   (c.departures > 0 AND c.returns > 0) AS cycled_here,
                   CASE WHEN c.cohort <> 'stayed' OR c.returns > 0
                        THEN COALESCE(c.event_at, julianday(c.first_seen_at)) END AS activity_at,
                   COALESCE(c.event_at, julianday(c.first_seen_at)) AS observed_at,
                   (SELECT GROUP_CONCAT(name, ', ') FROM (
                        SELECT g.name FROM group_members gm JOIN groups g ON g.id = gm.group_id
                         WHERE gm.did = c.did AND gm.confirmed IS 1 AND g.archived_at IS NULL
                         ORDER BY g.name COLLATE NOCASE, g.id
                    )) AS circles
              FROM cohorts c JOIN actors a USING (did)
             WHERE c.cohort = :cohort
        ), page AS (
            SELECT * FROM records ORDER BY {order_by}
             LIMIT :limit OFFSET :offset
        )
        SELECT counts.*, p.did, p.handle, p.display_name, p.avatar_url, p.verified_status,
               p.is_private, p.event_b, DATE(p.observed_at) AS observed_date,
               p.backfilled, p.departures, p.returns, p.circles
          FROM counts LEFT JOIN page p ON TRUE
         ORDER BY {order_by}
    """, {
        "a": a, "b": b, "cohort": cohort, "limit": limit, "offset": offset,
        "respect_opt_out": int(settings.respect_no_unauthenticated), "actor": settings.actor,
    }) as cursor:
        raw = await cursor.fetchall()
    return {
        "counts": {key: raw[0][key] for key in ("joined", "gone", "stayed", "cycled")},
        "rows": [dict(row) for row in raw if row["did"] is not None],
    }
