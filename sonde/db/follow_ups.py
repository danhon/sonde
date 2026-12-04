"""Follow-up candidates and decisions against their captured reply evidence."""

from typing import Literal

from sonde.config import settings
from sonde.db import store

RECENT_DAYS = 30
HISTORY_DAYS = 180
SNOOZE_DAYS = 7
Kind = Literal["reply", "reconnect"]
Action = Literal["snooze", "done", "restore"]

# The latest reply on a thread establishes its direction and supersedes older
# replies on that thread. Threadless replies can establish recent activity,
# but cannot establish who replied on a particular conversation.
_CANDIDATES = """
WITH observed AS (
    SELECT i.id, i.did, i.direction, NULLIF(TRIM(i.thread), '') AS thread,
           julianday(i.occurred_at) AS observed_at
      FROM interactions i
      JOIN actors a USING (did)
 LEFT JOIN follower_state fs USING (did)
     WHERE i.kind = 'reply' AND i.direction IN ('inbound', 'outbound')
       AND julianday(i.occurred_at) BETWEEN julianday(:now) - :history_days AND julianday(:now)
       AND fs.ignored_at IS NULL AND a.unservable_since IS NULL
       AND (:respect_opt_out = 0 OR COALESCE(a.labels, '') NOT LIKE '%no-unauthenticated%')
       AND a.did <> :actor AND a.handle COLLATE NOCASE IS NOT :actor
       AND a.did IS NOT (SELECT value FROM meta WHERE key = 'subject_did')
       AND (:evidence_id IS NULL OR i.did = (SELECT did FROM interactions WHERE id = :evidence_id))
), thread_replies AS (
    SELECT *, ROW_NUMBER() OVER (by_thread ORDER BY observed_at DESC, id DESC) AS latest,
           (MIN(direction) OVER by_thread <> MAX(direction) OVER by_thread) AS reciprocal
      FROM observed
    WINDOW by_thread AS (PARTITION BY did, thread)
), thread_activity AS (
    SELECT * FROM thread_replies WHERE latest = 1
), person_activity AS (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY did ORDER BY observed_at DESC, id DESC) AS latest_person
      FROM thread_activity
), exchanges AS (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY did ORDER BY observed_at DESC, id DESC) AS latest_exchange
      FROM thread_activity WHERE reciprocal = 1 AND thread IS NOT NULL
), candidates AS (
    SELECT 'reply' AS kind, id AS evidence_id, id AS conversation_id, did, observed_at
      FROM thread_activity
     WHERE direction = 'inbound' AND thread IS NOT NULL AND observed_at >= julianday(:now) - :recent_days
     UNION ALL
    SELECT 'reconnect', p.id, e.id, p.did, p.observed_at
      FROM person_activity p JOIN exchanges e USING (did)
     WHERE p.latest_person = 1 AND e.latest_exchange = 1
       AND p.observed_at < julianday(:now) - :recent_days
), decisions AS (
    SELECT c.*, COALESCE(s.revision, 0) AS revision, s.snoozed_until,
           CASE WHEN s.state = 'done' THEN 'done'
                WHEN s.state = 'snoozed' AND julianday(s.snoozed_until) > julianday(:now) THEN 'snoozed'
                ELSE 'open' END AS state
      FROM candidates c LEFT JOIN follow_up_states s USING (kind, evidence_id)
)
"""


def _parameters(evidence_id: int | None = None) -> dict:
    return {
        "evidence_id": evidence_id,
        "now": store.utcnow(),
        "actor": settings.actor,
        "respect_opt_out": int(settings.respect_no_unauthenticated),
        "recent_days": RECENT_DAYS,
        "history_days": HISTORY_DAYS,
        "snooze_days": SNOOZE_DAYS,
    }


async def queues() -> dict[str, list[dict]]:
    """Show the newest available item per person and allow undoing deferred items."""
    db = await store.connect()
    sql = _CANDIDATES + """, ranked AS (
        SELECT *, ROW_NUMBER() OVER (
            PARTITION BY kind, did, state ORDER BY observed_at DESC, evidence_id DESC
        ) AS position
          FROM decisions
    )
    SELECT r.kind, r.evidence_id, r.state, r.revision, DATE(r.snoozed_until) AS resume_date,
           DATE(r.observed_at) AS observed_date, DATE(i.occurred_at) AS conversation_date,
           i.uri AS post_uri, i.thread, a.did, a.handle, a.display_name, a.avatar_url,
           a.verified_status, (COALESCE(a.labels, '') LIKE '%no-unauthenticated%') AS is_private,
           (mf.did IS NOT NULL) AS is_mutual
      FROM ranked r
      JOIN interactions i ON i.id = r.conversation_id
      JOIN actors a ON a.did = r.did
 LEFT JOIN my_follows mf ON mf.did = a.did
     WHERE r.state <> 'open' OR r.position = 1
     ORDER BY r.observed_at DESC, r.evidence_id DESC
    """
    result: dict[str, list[dict]] = {"reply": [], "reconnect": [], "deferred": []}
    async with db.execute(sql, _parameters()) as cursor:
        for row in await cursor.fetchall():
            section = row["kind"] if row["state"] == "open" else "deferred"
            result[section].append(dict(row))
    return result


async def set_state(kind: Kind, evidence_id: int, revision: int, action: Action) -> None:
    """Validate the displayed evidence and change its state in one statement."""
    db = await store.connect()
    params = _parameters(evidence_id)
    params.update(kind=kind, revision=revision, action=action)
    # The revision changes even on restore so a replay of an earlier form
    # cannot undo a later decision or extend an expired snooze.
    sql = _CANDIDATES + """
    INSERT INTO follow_up_states (kind, evidence_id, revision, state, snoozed_until)
    SELECT kind, evidence_id, revision + 1,
           CASE :action WHEN 'done' THEN 'done' WHEN 'snooze' THEN 'snoozed' ELSE 'open' END,
           CASE WHEN :action = 'snooze'
                THEN strftime('%Y-%m-%dT%H:%M:%fZ', :now, '+' || :snooze_days || ' days') END
      FROM decisions
     WHERE kind = :kind AND evidence_id = :evidence_id AND revision = :revision
       AND ((:action = 'restore' AND state <> 'open') OR (:action <> 'restore' AND state = 'open'))
        ON CONFLICT (kind, evidence_id) DO UPDATE SET
           revision = excluded.revision, state = excluded.state, snoozed_until = excluded.snoozed_until
    """
    await db.execute(sql, params)
    await db.commit()
