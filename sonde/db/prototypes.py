"""Read-only probes for the measurement audit and circle crossover pages."""

import json
from collections import Counter, defaultdict
from datetime import date, timedelta
from itertools import combinations
from statistics import median

from sonde.config import settings
from sonde.db import store


async def measurement_audit(days: int) -> dict:
    db = await store.connect()
    async with db.execute(
        """SELECT MIN(first_day), MAX(last_day) FROM (
               SELECT MIN(day) AS first_day, MAX(day) AS last_day FROM daily_snapshots
               UNION ALL
               SELECT substr(MIN(started_at), 1, 10), substr(MAX(started_at), 1, 10)
                 FROM sync_runs WHERE kind = 'full'
           )"""
    ) as cur:
        first_day, last_day = await cur.fetchone()
    if last_day is None:
        return {"days": [], "latest_snapshot": None, "latest_run": None, "pending": 0}

    end = date.fromisoformat(last_day)
    start = max(date.fromisoformat(first_day), end - timedelta(days=days - 1))
    # Fetch yesterday as well, so the first listed day can show its change.
    async with db.execute(
        """SELECT day, followers_tracked, followers_reported, gained, lost,
                  followers_reported - followers_tracked AS gap
             FROM daily_snapshots WHERE day BETWEEN ? AND ?""",
        ((start - timedelta(days=1)).isoformat(), last_day),
    ) as cur:
        snapshots = {row["day"]: dict(row) for row in await cur.fetchall()}
    async with db.execute(
        """SELECT day, followers_reported - followers_tracked AS gap
             FROM daily_snapshots ORDER BY day DESC LIMIT 1"""
    ) as cur:
        latest_snapshot = await cur.fetchone()
    async with db.execute(
        """SELECT substr(started_at, 1, 10) AS day,
                  COUNT(*) FILTER (WHERE status = 'ok' AND completed AND pages_fetched > 0) AS complete,
                  COUNT(*) FILTER (WHERE status = 'failed') AS failed,
                  COUNT(*) FILTER (WHERE status = 'interrupted') AS interrupted,
                  COUNT(*) FILTER (WHERE status = 'needs_review') AS held,
                  COUNT(*) FILTER (WHERE status = 'overridden') AS overridden,
                  MAX(actors_seen) FILTER (WHERE status = 'ok' AND completed) AS seen
             FROM sync_runs
            WHERE kind = 'full' AND started_at >= ? AND started_at < date(?, '+1 day')
            GROUP BY day""",
        (start.isoformat(), last_day),
    ) as cur:
        runs = {row["day"]: dict(row) for row in await cur.fetchall()}
    async with db.execute(
        """SELECT ended_at, actors_seen, pages_fetched
             FROM sync_runs WHERE kind = 'full' AND status = 'ok' AND completed
               AND pages_fetched > 0 ORDER BY started_at DESC, id DESC LIMIT 1"""
    ) as cur:
        last_run = await cur.fetchone()
    async with db.execute(
        "SELECT COUNT(*) FROM follower_state WHERE is_current AND missed_sweeps > 0"
    ) as cur:
        pending = (await cur.fetchone())[0]

    shown = []
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        key = day.isoformat()
        snapshot = snapshots.get(key, {})
        previous = snapshots.get((day - timedelta(days=1)).isoformat(), {})
        gap, prior_gap = snapshot.get("gap"), previous.get("gap")
        run = runs.get(key, {})
        shown.append({
            "day": key, "gap_step": gap - prior_gap if gap is not None and prior_gap is not None else None,
            **{name: snapshot.get(name) for name in ("followers_tracked", "followers_reported", "gained", "lost")},
            **{name: run.get(name, 0) for name in ("complete", "failed", "interrupted", "held", "overridden")},
            "seen": run.get("seen"),
        })

    observed_steps = [abs(row["gap_step"]) for row in shown if row["gap_step"] is not None]
    return {"days": shown, "latest_snapshot": dict(latest_snapshot) if latest_snapshot else None,
            "latest_run": dict(last_run) if last_run else None,
            "pending": pending, "typical_step": median(observed_steps) if observed_steps else None}


async def circle_crossovers(left: str, right: str) -> dict:
    """Find shared destinations reached by separate circles of people you follow."""
    db = await store.connect()
    subject = await store.subject_did()
    visible = """
        SELECT a.did, a.handle, a.display_name, a.avatar_url, a.description, a.verified_status,
               (mf.did IS NOT NULL) AS followed, COALESCE(fs.is_current, 0) AS is_current
          FROM actors a LEFT JOIN follower_state fs USING (did) LEFT JOIN my_follows mf USING (did)
         WHERE fs.ignored_at IS NULL AND a.did IS NOT ? AND a.did IS NOT ?
           AND a.handle <> ? COLLATE NOCASE AND a.unservable_since IS NULL
           AND lower(trim(a.handle)) NOT IN ('', 'handle.invalid')
           AND (? = 0 OR COALESCE(a.labels, '') NOT LIKE '%no-unauthenticated%')
    """
    visibility_args = (subject, settings.actor, settings.actor, int(settings.respect_no_unauthenticated))
    async with db.execute(
        f"""WITH visible AS ({visible})
            SELECT g.slug, g.name, v.did, v.handle
              FROM group_members m JOIN groups g ON g.id = m.group_id
              JOIN visible v ON v.did = m.did
             WHERE m.confirmed = 1 AND g.archived_at IS NULL AND v.followed
             ORDER BY g.name COLLATE NOCASE, g.slug, v.did""",
        visibility_args,
    ) as cur:
        witnesses = await cur.fetchall()
    circles = {}
    memberships = defaultdict(set)
    names = {}
    for row in witnesses:
        slug, did = row["slug"], row["did"]
        circles[slug] = row["name"]
        memberships[did].add(slug)
        names[did] = row["handle"] or did

    async with db.execute(
        f"""WITH visible AS ({visible}), evidence AS MATERIALIZED (
                SELECT did, source_did, named
                  FROM shared_connection_evidence
                 WHERE source_did IN (SELECT value FROM json_each(?))
            )
            SELECT v.*, e.source_did
              FROM evidence e JOIN visible v ON v.did = e.did
             WHERE e.named OR v.is_current
             ORDER BY v.did""",
        (*visibility_args, json.dumps(list(memberships))),
    ) as cur:
        targets = {}
        connections = defaultdict(lambda: defaultdict(set))
        async for row in cur:
            did, source = row["did"], row["source_did"]
            if source not in memberships:
                continue
            if did not in targets:
                targets[did] = {key: row[key] for key in (
                    "did", "handle", "display_name", "avatar_url", "description", "verified_status",
                    "followed", "is_current")}
            for slug in memberships[source]:
                connections[did][slug].add(source)

    counts = Counter()
    unfollowed = Counter()
    for did, by_circle in connections.items():
        for a, b in combinations(sorted(by_circle), 2):
            if by_circle[a] - by_circle[b] and by_circle[b] - by_circle[a]:
                pair = (a, b)
                counts[pair] += 1
                unfollowed[pair] += not targets[did]["followed"]

    pairs = sorted(counts, key=lambda pair: (-counts[pair], pair))
    chosen = tuple(sorted((left, right))) if left and right else (pairs[0] if pairs else ())
    selected = []
    if counts[chosen]:
        left, right = chosen
        for did, by_circle in connections.items():
            if left not in by_circle or right not in by_circle:
                continue
            a_only = by_circle[left] - by_circle[right]
            b_only = by_circle[right] - by_circle[left]
            if not a_only or not b_only:
                continue
            left_sources = sorted(a_only, key=lambda source: (names[source].casefold(), source))
            right_sources = sorted(b_only, key=lambda source: (names[source].casefold(), source))
            selected.append({
                **targets[did], "left_count": len(left_sources), "right_count": len(right_sources),
                "left_sources": [(source, names[source]) for source in left_sources[:3]],
                "right_sources": [(source, names[source]) for source in right_sources[:3]],
            })
    selected.sort(key=lambda row: (-min(row["left_count"], row["right_count"]),
                                   -row["left_count"] - row["right_count"], row["did"]))
    return {
        "circles": circles, "witnesses": len(memberships), "targets": len(targets),
        "pairs": [{"left": pair[0], "right": pair[1], "total": counts[pair],
                   "unfollowed": unfollowed[pair]} for pair in pairs[:12]],
        "chosen": chosen, "total": len(selected), "rows": selected[:25],
    }
