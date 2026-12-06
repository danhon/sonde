"""Persistence and shared report reads for enrolled bot accounts."""

from datetime import datetime, timezone
import json

from sonde.bot_accounts import BotAccount
from sonde.config import settings
from sonde.db import store


def _utc(value: datetime | str) -> str:
    moment = datetime.fromisoformat(value) if isinstance(value, str) else value
    if moment.utcoffset() is None:
        raise ValueError("Bot analytics timestamps require a timezone")
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


async def ensure_account(account: BotAccount, now: datetime) -> None:
    db = await store.connect()
    await db.execute(
        """INSERT INTO bot_accounts (did, label, enrolled_at)
           VALUES (?, ?, ?)
           ON CONFLICT(did) DO UPDATE SET label = excluded.label, active = 1""",
        (account.did, account.label, _utc(now)),
    )
    await db.commit()


async def sync_accounts(accounts: list[BotAccount], now: datetime) -> None:
    for account in accounts:
        await ensure_account(account, now)
    db = await store.connect()
    await db.execute(
        """UPDATE bot_accounts SET active = 0
           WHERE active = 1 AND did NOT IN (SELECT value FROM json_each(?))""",
        (json.dumps([account.did for account in accounts]),),
    )
    await db.commit()


async def finish_collection(did: str, when: datetime, *, handle: str | None = None,
                            error: str | None = None) -> None:
    db = await store.connect()
    completed_at = _utc(when)
    await db.execute(
        """UPDATE bot_accounts
              SET handle = COALESCE(?, handle), last_attempt_at = ?, last_error = ?,
                  last_sync_at = COALESCE(?, last_sync_at)
            WHERE did = ?""",
        (handle, completed_at, error, completed_at if error is None else None, did),
    )
    await db.commit()


def _actor_values(actor: dict, now: str) -> tuple:
    verification = actor.get("verification") or {}
    followers = actor.get("followersCount")
    labels = actor.get("labels")
    has_verification = "verification" in actor or followers is not None
    return (
        actor["did"], actor.get("handle"), actor.get("displayName"), actor.get("avatar"),
        verification.get("verifiedStatus", "none") if has_verification else None,
        verification.get("trustedVerifierStatus", "none") if has_verification else None,
        followers, now if followers is not None else None,
        json.dumps([label.get("val") for label in labels]) if labels is not None else None,
    )


async def save_collection(did: str, stream: str, rows: list[dict], *,
                          actors: list[dict] | None = None,
                          starts_at: datetime | None = None,
                          ends_at: datetime | None = None) -> None:
    """Persist observed rows before publishing the span the fetch established."""
    db = await store.connect()
    if stream == "interactions":
        if actors:
            now = _utc(datetime.now(timezone.utc))
            await db.executemany(
                """INSERT INTO bot_actors
                      (did, handle, display_name, avatar_url, verified_status,
                       trusted_verifier_status, followers_count, counts_at, labels)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(did) DO UPDATE SET
                       handle = COALESCE(excluded.handle, handle),
                       display_name = COALESCE(excluded.display_name, display_name),
                       avatar_url = COALESCE(excluded.avatar_url, avatar_url),
                       verified_status = COALESCE(excluded.verified_status, verified_status),
                       trusted_verifier_status = COALESCE(excluded.trusted_verifier_status, trusted_verifier_status),
                       followers_count = COALESCE(excluded.followers_count, followers_count),
                       counts_at = COALESCE(excluded.counts_at, counts_at),
                       labels = COALESCE(excluded.labels, labels)""",
                [_actor_values(actor, now) for actor in actors],
            )
        await db.executemany(
            """INSERT INTO bot_interactions
                  (account_did, kind, uri, actor_did, subject_uri, occurred_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(account_did, kind, uri) DO NOTHING""",
            [(did, row["kind"], row["uri"], row["actor_did"], row.get("subject_uri"),
              _utc(row["occurred_at"])) for row in rows],
        )
    elif stream == "posts":
        await db.executemany(
            """INSERT INTO bot_posts (account_did, uri, kind, text, published_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(account_did, uri) DO UPDATE SET
                   kind = excluded.kind, text = excluded.text""",
            [(did, row["uri"], row["kind"], row["text"], _utc(row["published_at"])) for row in rows],
        )
    else:
        raise ValueError("Unknown bot collection stream")

    if starts_at is not None and ends_at is not None and starts_at <= ends_at:
        # Extend the earliest overlapping span. Reads coalesce any other
        # spans now contained by it, including gaps that were filled.
        start, end = _utc(starts_at), _utc(ends_at)
        await db.execute(
            """INSERT INTO bot_coverage (account_did, stream, starts_at, ends_at)
               SELECT ?, ?, COALESCE(MIN(starts_at), ?), MAX(COALESCE(MAX(ends_at), ?), ?)
                 FROM bot_coverage
                WHERE account_did = ? AND stream = ? AND starts_at <= ? AND ends_at >= ?
               ON CONFLICT(account_did, stream, starts_at)
               DO UPDATE SET ends_at = MAX(bot_coverage.ends_at, excluded.ends_at)""",
            (did, stream, start, end, end, did, stream, end, start),
        )
    await db.commit()


async def accounts() -> list[dict]:
    db = await store.connect()
    async with db.execute("SELECT * FROM bot_accounts ORDER BY active DESC, label COLLATE NOCASE, did") as rows:
        return [dict(row) for row in await rows.fetchall()]


async def activity(did: str, start: datetime, end: datetime) -> list[dict]:
    db = await store.connect()
    async with db.execute(
        """SELECT i.*, a.handle, a.display_name, a.avatar_url, a.verified_status,
                  a.trusted_verifier_status, a.followers_count
             FROM bot_interactions i
             LEFT JOIN bot_actors a ON a.did = i.actor_did
             LEFT JOIN follower_state f ON f.did = i.actor_did
            WHERE i.account_did = ? AND i.occurred_at >= ? AND i.occurred_at < ?
              AND f.ignored_at IS NULL
              AND (NOT ? OR COALESCE(a.labels, '') NOT LIKE '%no-unauthenticated%')
            ORDER BY i.occurred_at, i.uri, i.kind""",
        (did, _utc(start), _utc(end), settings.respect_no_unauthenticated),
    ) as rows:
        return [dict(row) for row in await rows.fetchall()]


async def history_page(did: str, kind: str, before: tuple[str, str, int] | None, limit: int):
    """Newest first, with a stable cursor across both streams and equal timestamps."""
    db = await store.connect()
    after_clause = ""
    parameters = [did, kind, kind, settings.respect_no_unauthenticated, did, kind]
    if before is not None:
        after_clause = "WHERE (occurred_at, direction, event_id) < (?, ?, ?)"
        parameters.extend(before)
    parameters.append(limit)
    async with db.execute("SELECT last_sync_at FROM bot_accounts WHERE did = ? AND active = 1", (did,)) as result:
        account = await result.fetchone()
    async with db.execute(f"""
        WITH events AS (
            SELECT i.kind, 'received' AS direction, i.occurred_at, i.rowid AS event_id,
                   CASE WHEN i.kind = 'like' THEN i.subject_uri ELSE i.uri END AS post_uri,
                   NULL AS text, i.actor_did, a.handle, a.display_name, a.avatar_url
              FROM bot_interactions i
              JOIN bot_accounts bot ON bot.did = i.account_did AND bot.active = 1
              LEFT JOIN bot_actors a ON a.did = i.actor_did
              LEFT JOIN follower_state f ON f.did = i.actor_did
             WHERE i.account_did = ? AND i.kind IN ('reply', 'mention', 'like')
               AND (? = 'all' OR i.kind = ?) AND f.ignored_at IS NULL
               AND (NOT ? OR COALESCE(a.labels, '') NOT LIKE '%no-unauthenticated%')
            UNION ALL
            SELECT p.kind, 'sent', p.published_at, p.rowid, p.uri, p.text, p.account_did, bot.handle, bot.label, NULL
              FROM bot_posts p
              JOIN bot_accounts bot ON bot.did = p.account_did AND bot.active = 1
             WHERE p.account_did = ? AND p.kind = 'reply' AND ? IN ('all', 'reply')
        )
        SELECT * FROM events {after_clause}
        ORDER BY occurred_at DESC, direction DESC, event_id DESC
        LIMIT ?
        """, parameters) as result:
        return account["last_sync_at"] if account else None, await result.fetchall()


async def posts(did: str, start: datetime, end: datetime) -> list[dict]:
    db = await store.connect()
    async with db.execute(
        """SELECT uri, kind, text, published_at FROM bot_posts
            WHERE account_did = ? AND published_at >= ? AND published_at < ?
            ORDER BY published_at, uri""",
        (did, _utc(start), _utc(end)),
    ) as rows:
        return [dict(row) for row in await rows.fetchall()]


async def post(did: str, uri: str) -> dict | None:
    db = await store.connect()
    async with db.execute(
        """SELECT uri, kind, text, published_at FROM bot_posts WHERE account_did = ? AND uri = ?""",
        (did, uri),
    ) as rows:
        row = await rows.fetchone()
    return dict(row) if row else None


async def coverage(did: str) -> list[dict]:
    db = await store.connect()
    async with db.execute(
        """SELECT stream, starts_at, ends_at FROM bot_coverage
            WHERE account_did = ? ORDER BY stream, starts_at""", (did,)
    ) as rows:
        merged: list[dict] = []
        for row in await rows.fetchall():
            last = merged[-1] if merged else None
            if last and last["stream"] == row["stream"] and last["ends_at"] >= row["starts_at"]:
                last["ends_at"] = max(last["ends_at"], row["ends_at"])
            else:
                merged.append(dict(row))
    return merged


async def actors_needing_counts(dids: list[str], before: datetime) -> list[str]:
    db = await store.connect()
    async with db.execute(
        """SELECT eligible.value
             FROM json_each(?) AS eligible
             LEFT JOIN bot_actors a ON a.did = eligible.value
            WHERE a.counts_at IS NULL OR a.counts_at < ?""",
        (json.dumps(list(dict.fromkeys(dids))), _utc(before)),
    ) as rows:
        return [row[0] for row in await rows.fetchall()]
