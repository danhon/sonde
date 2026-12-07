"""Live audience queries and the operator's named filter sets."""

from dataclasses import asdict, dataclass
import json
from typing import Mapping

from sonde.config import settings
from sonde.db import store

PAGE_SIZE = 50
ORDERS = {
    "influence": "influence_score",
    "followers": "followers_count",
    "handle": "NULLIF(handle, '') COLLATE NOCASE",
    "recent": "julianday(first_seen_at)",
    "status": "is_current",
}


@dataclass(frozen=True)
class Filters:
    q: str = ""
    state: str = "current"
    circle: str = ""
    verified: str = ""
    mutual: str = ""
    min_followers: str = ""
    activity: str = ""
    days: str = "30"
    order: str = "influence"
    direction: str = "desc"

    @classmethod
    def parse(cls, params: Mapping) -> "Filters":
        def choice(name: str, values, default: str = "") -> str:
            value = params.get(name)
            return value if value in values else default

        def text(name: str, maximum: int) -> str:
            value = params.get(name)
            return value.strip()[:maximum] if isinstance(value, str) else ""

        floor = text("min_followers", 20)
        if not floor.isascii() or not floor.isdigit() or int(floor) > 2**63 - 1:
            floor = ""
        order = choice("order", ORDERS, "influence")
        return cls(
            q=text("q", 120), state=choice("state", ("current", "former", "all"), "current"),
            circle=text("circle", 48), verified=choice("verified", ("yes", "no")),
            mutual=choice("mutual", ("yes", "no")), min_followers=floor,
            activity=choice("activity", ("inbound", "outbound", "both", "quiet")),
            days=choice("days", ("7", "30", "90"), "30"),
            order=order,
            direction=choice("direction", ("asc", "desc"), "asc" if order == "handle" else "desc"),
        )


async def matching(filters: Filters, page: int) -> tuple[list[dict], dict]:
    db = await store.connect()
    subject = await store.subject_did()
    where = [
        "fs.ignored_at IS NULL", "a.handle IS NOT ?", "a.did IS NOT ?", "a.did IS NOT ?",
    ]
    params = [settings.actor, settings.actor, subject]
    if settings.respect_no_unauthenticated:
        where.append("COALESCE(a.labels, '') NOT LIKE '%no-unauthenticated%'")
    if filters.state != "all":
        where.append("fs.is_current = ?")
        params.append(int(filters.state == "current"))
    if filters.circle:
        where.append("""
            EXISTS (SELECT 1 FROM group_members m JOIN groups g ON g.id = m.group_id
                     WHERE m.did = a.did AND g.slug = ? AND g.archived_at IS NULL
                       AND COALESCE(m.confirmed, 1) = 1)
        """)
        params.append(filters.circle)
    if filters.verified:
        where.append("(a.verified_status IS 'valid') = ?")
        params.append(int(filters.verified == "yes"))
    if filters.mutual:
        where.append("(fs.is_current = 1 AND mf.did IS NOT NULL) = ?")
        params.append(int(filters.mutual == "yes"))
    if filters.min_followers:
        where.append("a.followers_count >= ?")
        params.append(int(filters.min_followers))
    if filters.q:
        # The search box takes text literally, including % and _.
        escaped = filters.q.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        where.append("(a.handle LIKE ? ESCAPE '!' OR a.display_name LIKE ? ESCAPE '!' "
                     "OR a.description LIKE ? ESCAPE '!')")
        params.extend([f"%{escaped}%"] * 3)
    if filters.activity:
        activity = """
            SELECT 1 FROM interactions i WHERE i.did = a.did AND i.direction = ?
              AND julianday(i.occurred_at) BETWEEN julianday('now', ?) AND julianday('now')
        """
        directions = (
            ("inbound", "outbound") if filters.activity in ("both", "quiet")
            else (filters.activity,)
        )
        for direction in directions:
            verb = "NOT EXISTS" if filters.activity == "quiet" else "EXISTS"
            where.append(f"{verb} ({activity})")
            params.extend((direction, f"-{filters.days} days"))

    arrow = "ASC" if filters.direction == "asc" else "DESC"
    order = f"{ORDERS[filters.order]} {arrow} NULLS LAST, did"
    # One statement keeps the visible page and its totals on the same snapshot.
    async with db.execute(
        f"""WITH matching AS (
                SELECT a.did, a.handle, a.display_name, a.avatar_url, a.followers_count,
                       a.influence_score, a.verified_status, fs.is_current, fs.first_seen_at,
                       (fs.is_current = 1 AND mf.did IS NOT NULL) AS is_mutual,
                       (COALESCE(a.labels, '') LIKE '%no-unauthenticated%') AS is_private
                  FROM follower_state fs JOIN actors a USING (did)
                  LEFT JOIN my_follows mf USING (did)
                 WHERE {' AND '.join(where)}
            ), totals AS (
                SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE is_current) AS current,
                       COUNT(*) FILTER (WHERE verified_status = 'valid') AS verified,
                       COUNT(*) FILTER (WHERE is_mutual) AS mutual
                  FROM matching
            )
            SELECT members.*, totals.* FROM totals
            LEFT JOIN (SELECT * FROM matching ORDER BY {order} LIMIT ? OFFSET ?) members
                ON TRUE
            ORDER BY {order}""",
        (*params, PAGE_SIZE, (page - 1) * PAGE_SIZE),
    ) as cur:
        records = [dict(row) for row in await cur.fetchall()]
    counts = {key: records[0][key] for key in ("total", "current", "verified", "mutual")}
    return [row for row in records if row["did"] is not None], counts


async def segments() -> list[dict]:
    db = await store.connect()
    async with db.execute(
        "SELECT id, name, filters, revision FROM audience_segments ORDER BY name, id"
    ) as cur:
        return [{**row, "filters": Filters.parse(json.loads(row["filters"]))}
                for row in await cur.fetchall()]


async def save(name: str, filters: Filters, segment_id: int | None, revision: int) -> int | None:
    payload = json.dumps(asdict(filters))
    db = await store.connect()
    if segment_id is None:
        sql = """INSERT INTO audience_segments (name, filters) VALUES (?, ?)
                 ON CONFLICT (name) DO NOTHING RETURNING id"""
        params = (name, payload)
    else:
        sql = """UPDATE audience_segments
                    SET name = ?, filters = ?, revision = revision + 1
                  WHERE id = ? AND revision = ?
                    AND NOT EXISTS (
                        SELECT 1 FROM audience_segments WHERE name = ? AND id <> ?
                    )
              RETURNING id"""
        params = (name, payload, segment_id, revision, name, segment_id)
    async with db.execute(sql, params) as cur:
        row = await cur.fetchone()
    await db.commit()
    return row["id"] if row else None


async def delete(segment_id: int, revision: int) -> bool:
    db = await store.connect()
    async with db.execute(
        "DELETE FROM audience_segments WHERE id = ? AND revision = ?", (segment_id, revision)
    ) as cur:
        deleted = cur.rowcount > 0
    await db.commit()
    return deleted
