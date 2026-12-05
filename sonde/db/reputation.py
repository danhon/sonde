"""Compare the operator's captured important arrivals and sustained attention."""

from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import quote

from sonde.config import settings
from sonde.db import post_responses, store


WINDOW_DAYS = 30
PREVIEW_SIZE = 5
PAGE_SIZE = 25
RESPONSE_PREVIEW_SIZE = 6
SIGNALS = {"arrivals": "Important arrivals", "responders": "Sustained attention", "likes": "Repeat likes",
           "replies": "Repeat replies", "shares": "Repeat public shares"}
_SIGNAL_BY_KIND = {"like": "likes", "reply": "replies", "quote": "shares", "repost": "shares"}


def _instant(value: str) -> datetime:
    when = datetime.fromisoformat(value)
    return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=timezone.utc)


def _profile_url(did: str) -> str:
    return f"https://bsky.app/profile/{quote(did, safe=':')}"


def _post_url(uri: str | None) -> str | None:
    if not uri or not uri.startswith("at://did:"):
        return None
    did, _, key = uri[5:].partition("/app.bsky.feed.post/")
    if "/" in did or key in {".", ".."} or not post_responses.RECORD_KEY.fullmatch(key):
        return None
    return f"{_profile_url(did)}/post/{quote(key, safe=':')}"


async def _arrival_intervals(start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Use a completed full baseline and closely spaced, successful follower sweeps.

    A completed head run may have hit its page cap. A capped run or an older
    head run with no recorded cap outcome cannot bridge coverage gaps.
    Sweep completion brackets the event log's detection times. Sweeps can
    miss transient follows and detect a follow after it happened.
    """
    maximum_gap = timedelta(minutes=2 * settings.head_sweep_minutes)
    db = await store._db()
    async with db.execute(
        """WITH sweeps AS MATERIALIZED (
               SELECT kind, ended_at, julianday(ended_at) AS moment,
                      (status = 'ok' AND completed = 1 AND pages_fetched > 0
                       AND (kind = 'full' OR head_capped = 0)) AS usable
                 FROM sync_runs
                WHERE kind IN ('head', 'full')
           )
           SELECT ended_at, usable FROM sweeps
            WHERE moment >= (SELECT MIN(moment) FROM sweeps WHERE kind = 'full' AND usable)
              AND moment BETWEEN julianday(:first) AND julianday(:last)
            ORDER BY moment""",
        {"first": (start - maximum_gap).isoformat(),
         "last": (end + maximum_gap).isoformat()},
    ) as cur:
        sweeps = [(_instant(row[0]), row[1]) for row in await cur.fetchall()]

    intervals = []
    can_bridge = False
    for when, usable in sweeps:
        if not usable:
            can_bridge = False
            continue
        if can_bridge and when - intervals[-1][1] <= maximum_gap:
            intervals[-1] = (intervals[-1][0], when)
        else:
            intervals.append((when, when))
        can_bridge = True
    return intervals


async def _captured_responses(did: str, start: datetime, end: datetime) -> list:
    prefix = post_responses.post_prefix(did)
    db = await store._db()
    # SQLite's julianday rounds fractional seconds. Use it to bound the read,
    # then assign records to the exact half-open UTC windows from their ISO time.
    async with db.execute(
        f"""WITH {post_responses.visible_capture_ctes()}, responses AS (
               SELECT id, did, kind, subject FROM visible
                WHERE NOT unconfirmed AND {post_responses.RECORD_KEY_SQL}
               UNION ALL
               SELECT i.id, i.did, i.kind, NULL AS subject
                 FROM interactions i
                 LEFT JOIN follower_state fs ON fs.did = i.did
                 LEFT JOIN actors a ON a.did = i.did
                WHERE i.direction = 'inbound' AND i.kind = 'reply' AND i.reply_parent IS NULL
                  AND fs.ignored_at IS NULL
                  AND (NOT :hide_private OR COALESCE(a.labels, '') NOT LIKE '%no-unauthenticated%')
           ), outbound_roots AS (
               SELECT uri, MAX(thread) AS root
                 FROM interactions
                WHERE direction = 'outbound' AND kind = 'reply' AND uri GLOB :pattern
                  AND thread IS NOT NULL AND thread != uri
                GROUP BY uri
           )
           SELECT r.did, r.kind, r.subject, i.uri, i.thread, i.occurred_at, outbound_roots.root,
                  a.handle, a.display_name
             FROM responses r
             JOIN interactions i ON i.id = r.id
             LEFT JOIN outbound_roots ON outbound_roots.uri = r.subject
             LEFT JOIN actors a ON a.did = r.did
            WHERE r.did != :operator AND julianday(i.occurred_at) BETWEEN julianday(:start) AND julianday(:end)
            ORDER BY i.id""",
        {"hide_private": settings.respect_no_unauthenticated, "operator": did,
         "pattern": prefix + "*", "rkey_start": len(prefix) + 1,
         "start": start.isoformat(), "end": end.isoformat()},
    ) as cur:
        return await cur.fetchall()


def _covered(intervals: list[tuple[datetime, datetime]], start: datetime, end: datetime) -> bool:
    return any(left <= start and end <= right for left, right in intervals)


def _signal_counts(records: dict, covered: dict) -> dict:
    current = len(records["current"])
    previous = len(records["previous"])
    return {
        "current_count": current if current or covered["current"] else None,
        "previous_count": previous if previous or covered["previous"] else None,
        "current_covered": covered["current"], "previous_covered": covered["previous"],
        "delta": current - previous if all(covered.values()) else None,
    }


def _response_order(person: dict) -> list[dict]:
    return sorted(person["responses"], key=lambda response: response["occurred_at"], reverse=True)


def _responder_preview(person: dict) -> dict:
    # Show a record from each distinct post/conversation before adding more
    # from the same one, so a busy conversation can't crowd out the evidence.
    first_by_unit = {}
    remaining = []
    for response in _response_order(person):
        unit = response["unit"]
        if unit in first_by_unit:
            remaining.append(response)
        else:
            first_by_unit[unit] = response
    responses = [*first_by_unit.values(), *remaining][:RESPONSE_PREVIEW_SIZE]
    return {**person, "profile_url": _profile_url(person["did"]), "responses": responses,
            "response_total": len(person["responses"])}


def _observations(key: str, rows: list[dict]) -> list[dict]:
    return rows if key == "arrivals" else [_responder_preview(person) for person in rows]


def _view_evidence(records: dict, key: str, period: str, page: int, person: str | None) -> dict:
    rows = records[key][period]
    selected_person = None
    offset = (page - 1) * PAGE_SIZE
    if person is None:
        visible = _observations(key, rows[offset:offset + PAGE_SIZE])
    else:
        selected_person = next((row for row in rows if row["did"] == person), None)
        rows = _response_order(selected_person) if selected_person else []
        visible = rows[offset:offset + PAGE_SIZE]
        if selected_person:
            selected_person = {name: selected_person[name] for name in ("did", "handle", "display_name", "units")}
            selected_person["profile_url"] = _profile_url(person)
    return {"signal": key, "period": period, "person": selected_person, "rows": visible,
            "total": len(rows), "first": offset + 1, "last": offset + len(visible),
            "page": page, "has_next": offset + PAGE_SIZE < len(rows)}


async def _compare(
    as_of: date | None, *, evidence: bool, signal: str | None = None, selected_period: str = "current",
    page: int = 1, person_did: str | None = None,
) -> dict:
    from sonde.db.important_followers import important_arrivals

    as_of = as_of or datetime.now(timezone.utc).date()
    end = _midnight(as_of)
    split = end - timedelta(days=WINDOW_DAYS)
    start = split - timedelta(days=WINDOW_DAYS)
    periods = {"current": (split, end), "previous": (start, split)}
    windows = {period: {"start": left.date(), "end": right.date(), "unconfirmed_replies": 0,
                        "through": (right - timedelta(days=1)).date(), "unconfirmed_threads": 0,
                        "unconfirmed_reply_threads": 0}
               for period, (left, right) in periods.items()}

    operator = await post_responses.operator_did()
    arrival_coverage = await _arrival_intervals(start, end)
    notification_coverage = await post_responses.coverage_intervals() if operator else []
    records = {key: {period: [] for period in periods} for key in SIGNALS}
    for arrival in await important_arrivals(start, end):
        period = "current" if arrival["detected_at"] >= split else "previous"
        records["arrivals"][period].append(arrival)

    dated_responses = []
    known_roots = {}
    captures = await _captured_responses(operator, start, end) if operator else []
    for row in captures:
        try:
            occurred = _instant(row["occurred_at"])
        except (ValueError, OverflowError):
            continue
        if not start <= occurred < end:
            continue
        period = "current" if occurred >= split else "previous"
        if row["subject"] is None:
            windows[period]["unconfirmed_replies"] += 1
            continue

        target_url = _post_url(row["subject"])
        root_url = _post_url(row["thread"]) if row["kind"] == "reply" else None
        recorded_root = _post_url(row["root"])
        if recorded_root:
            known_roots[target_url] = recorded_root
        elif root_url and root_url != target_url:
            known_roots.setdefault(target_url, root_url)
        dated_responses.append((period, occurred, row, target_url))

    people = defaultdict(dict)
    known_conversations = set(known_roots) | set(known_roots.values())
    for period, occurred, row, target_url in dated_responses:
        kind = row["kind"]
        did = row["did"]
        conversation = known_roots.get(target_url, target_url)
        if target_url not in known_conversations:
            windows[period]["unconfirmed_threads"] += 1
            if kind == "reply":
                windows[period]["unconfirmed_reply_threads"] += 1
        unit_by_signal = ((_SIGNAL_BY_KIND[kind], conversation if kind == "reply" else target_url),
                          ("responders", conversation))
        for response_signal, unit in unit_by_signal:
            person = people[period, response_signal].setdefault(did, {
                "display_name": row["display_name"], "handle": row["handle"],
                "did": did, "units": set(), "responses": [],
            })
            person["units"].add(unit)
            if not evidence or (signal is not None and (signal != response_signal or selected_period != period
                                                         or person_did not in {None, did})):
                continue
            uri = row["uri"] or ""
            record_url = None
            if kind in {"reply", "quote"} and uri.startswith(post_responses.post_prefix(did)):
                record_url = _post_url(uri)
            person["responses"].append({
                "kind": kind, "occurred_at": occurred, "target_url": target_url, "record_url": record_url,
                "unit": unit,
            })

    for (period, key), group in people.items():
        for person in group.values():
            if len(person["units"]) >= 2:
                person["units"] = len(person["units"])
                records[key][period].append(person)
        if evidence:
            records[key][period].sort(key=lambda p: (-p["units"], (p["handle"] or p["did"]).casefold(), p["did"]))

    signals = {}
    for key, label in SIGNALS.items():
        intervals = arrival_coverage if key == "arrivals" else notification_coverage
        covered = {period: _covered(intervals, left, right) for period, (left, right) in periods.items()}
        if key in {"replies", "responders"}:
            thread_gaps = "unconfirmed_reply_threads" if key == "replies" else "unconfirmed_threads"
            covered = {period: complete and windows[period]["unconfirmed_replies"] == 0
                       and windows[period][thread_gaps] == 0
                       for period, complete in covered.items()}
        signals[key] = {"label": label, "href": f"/reputation?as_of={as_of.isoformat()}#{key}",
                        **_signal_counts(records[key], covered)}
        if evidence and signal is None:
            signals[key].update({f"{name}_evidence": _observations(key, rows[:PREVIEW_SIZE])
                                 for name, rows in records[key].items()})

    selection = _view_evidence(records, signal, selected_period, page, person_did) if signal else None
    return {"as_of": as_of, "operator_resolved": bool(operator), "signals": signals,
            "selection": selection, **windows}


async def reputation_summary(as_of: date | None = None) -> dict:
    """Counts and stable evidence links for the dashboard."""
    return await _compare(as_of, evidence=False)


async def reputation_report(
    as_of: date | None = None, *, signal: str | None = None, period: str = "current",
    page: int = 1, person: str | None = None,
) -> dict:
    """Preview each evidence list, or open a page of a roster or person's records."""
    return await _compare(as_of, evidence=True, signal=signal, selected_period=period, page=page, person_did=person)
