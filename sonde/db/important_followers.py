"""Explainable public standing and evidence from the operator's circles."""

import json
from dataclasses import dataclass
from datetime import date, datetime, timezone
from itertools import groupby
from sqlite3 import Row

from sonde.affiliations import KIND_WEIGHT, kind_from_role
from sonde.config import settings
from sonde.db import store
from sonde.institutions import attestation_evidence, institution_domain_matches


_VISIBLE = """
    fs.ignored_at IS NULL
    AND a.handle IS NOT :actor AND a.did IS NOT :actor
    AND a.did IS NOT (SELECT value FROM meta WHERE key = 'subject_did')
    AND (NOT :hide_private OR COALESCE(a.labels, '') NOT LIKE '%no-unauthenticated%')
"""

_INSTITUTION_REASONS = {
    "domain": "Profile uses {name}’s domain",
    "corroborated": "Affiliation with {name} corroborated",
}


@dataclass(frozen=True)
class _Reason:
    kind: str
    text: str
    # Compare qualifying evidence in three broad bands. Within a band,
    # editorial recognition and institutional evidence take precedence over
    # audience size. The raw measure orders people with the same kind of evidence.
    rank: tuple[int, int, float]


def _visibility_parameters() -> dict:
    return {"actor": settings.actor, "hide_private": settings.respect_no_unauthenticated}


def _person(row: Row) -> dict:
    return {"did": row["did"], "handle": row["handle"], "display_name": row["display_name"],
            "detail_url": f"/followers/{row['did']}"}


def _name_order(person: dict) -> tuple[str, str]:
    return (person["handle"] or person["display_name"] or "").casefold(), person["did"]


def _reach(row: Row) -> _Reason | None:
    followers = row["followers_count"] or 0
    floor = settings.large_account_followers
    if followers <= floor:
        return None
    band = 1 + (followers >= 5 * floor) + (followers >= 10 * floor)
    return _Reason("reach", f"{followers:,} Bluesky followers", (band, 0, followers))


def _recognition(row: Row) -> list[_Reason]:
    if not row["wikidata_id"]:
        return []
    sitelinks = row["wikidata_sitelinks"] or 0
    views = row["wikipedia_views_30d"] or 0
    reasons = []
    # A matched article needs independent editorial breadth or substantial
    # readership. Pageviews apply to the English article Sonde actually measured.
    if sitelinks >= 10:
        band = 1 + (sitelinks >= 25) + (sitelinks >= 50)
        reasons.append(_Reason("recognition", f"Wikidata links to {sitelinks:,} Wikimedia pages",
                               (band, 3, sitelinks)))
    if row["wikipedia_title"] and views >= 5_000:
        band = 1 + (views >= 15_000) + (views >= 30_000)
        reasons.append(_Reason("recognition", f"{views:,} Wikipedia views in 30 days",
                               (band, 2, views)))
    return reasons


def _institution_reason(text: str, strength: float) -> _Reason | None:
    # Use the existing institution-weight scale. An ordinary affiliation with
    # the default-weight organisation does not clear this threshold by itself.
    if strength < .72:
        return None
    band = 1 + (strength >= .85) + (strength >= .95)
    return _Reason("institution", text, (band, 1, strength))


def _supported_institution(person: Row, method: str, name: str, *,
                           domains: str | None, verifier_did: str | None,
                           role: str | None = None) -> str | None:
    if method in {"attested", "roster"}:
        return attestation_evidence(name, verified_status=person["verified_status"],
                                    verifications=person["verifications"], domains=domains, verifier_did=verifier_did,
                                    require_current=method == "roster")
    if method == "domain" and not institution_domain_matches(person["handle"], domains):
        return None
    if method == "wikidata":
        if role:
            return f"Wikidata records the role {role}"
        return f"Wikidata lists {name} as an employer"
    if method in _INSTITUTION_REASONS:
        return _INSTITUTION_REASONS[method].format(name=name)
    return None


def _affiliation(row: Row) -> _Reason | None:
    name = row["org_name"]
    kind = row["affiliation_kind"]
    role = row["role"]
    confirmed = row["confirmed"] == 1
    if (not name or row["confirmed"] == 0 or kind in {"former", "own_publication"}
            or kind_from_role(role) == "former"):
        return None
    method = row["method"]
    if confirmed:
        if role and role != name:
            text = f"{role} at {name} · confirmed"
        else:
            text = f"Affiliation with {name} confirmed"
    else:
        if row["confidence"] < .90:
            return None
        text = _supported_institution(row, method, name, role=role, domains=row["affiliation_domains"],
                                      verifier_did=row["affiliation_verifier_did"])
        if text is None:
            return None

    # Verification, domain and roster can substantiate a connection. Titles
    # and seniority on those rows can still come from the person's bio.
    kind_weight = KIND_WEIGHT.get(kind, 1.0) if confirmed or method == "wikidata" else 1.0
    confidence = 1.0 if confirmed else row["confidence"]
    strength = min(1.0, confidence * kind_weight * row["org_weight"])
    return _institution_reason(text, strength)


def _legacy_institution(person: Row, affiliations: list[Row]) -> _Reason | None:
    name = person["institution_name"]
    method = person["institution_method"]
    confidence = person["institution_confidence"]
    if (not name or (confidence is not None and confidence < .90)
            or kind_from_role(person["institution_role"]) == "former"):
        return None
    # A former or dismissed modern row can supersede the old best-match
    # columns for the same institution. Other institutions are independent.
    if any(row["org_name"] and row["org_name"].casefold() == name.casefold()
           and (row["confirmed"] == 0 or row["affiliation_kind"] == "former"
                or kind_from_role(row["role"]) == "former") for row in affiliations):
        return None
    text = _supported_institution(person, method, name, domains=person["legacy_domains"],
                                  verifier_did=person["legacy_verifier_did"])
    return _institution_reason(text, person["institution_score"] or 0) if text else None


def _public_reasons(person: Row, affiliations: list[Row]) -> list[_Reason]:
    reasons = _recognition(person)
    reasons.extend(reason for row in affiliations if (reason := _affiliation(row)))
    if reach := _reach(person):
        reasons.append(reach)
    if legacy := _legacy_institution(person, affiliations):
        reasons.append(legacy)
    unique = {}
    for reason in sorted(reasons, key=lambda reason: reason.rank, reverse=True):
        unique.setdefault(reason.text, reason)
    return list(unique.values())


async def _public_people(window: tuple[datetime, datetime] | None = None) -> list[tuple[Row, list[_Reason]]]:
    parameters = _visibility_parameters()
    arrivals_join = ""
    arrivals_column = ""
    state_filter = "AND fs.is_current = 1"
    if window is not None:
        # An indexed upper and lower bound on storage dates keeps scans short.
        # Expand by one day for historical timestamps stored with offsets.
        # Python compares the exact UTC timestamps below at full precision.
        start, end = window
        parameters.update(
            scan_start=date.fromordinal(max(1, start.date().toordinal() - 1)).isoformat(),
            scan_end=date.fromordinal(min(date.max.toordinal(), end.date().toordinal() + 1)).isoformat(),
            followed=store.ALERT_EVENTS[0], returned=store.ALERT_EVENTS[1],
        )
        arrivals_column = ", events.arrivals"
        arrivals_join = """
            JOIN (
                SELECT did, json_group_array(json_object('id', id, 'event', event,
                                                       'detected_at', detected_at)) AS arrivals
                  FROM follow_events
                 WHERE event IN (:followed, :returned)
                   AND detected_at BETWEEN :scan_start AND :scan_end || 'Z'
                 GROUP BY did
            ) events USING (did)
        """
        state_filter = ""

    db = await store.connect()
    async with db.execute(
        f"""SELECT a.did, a.handle, a.display_name, a.followers_count,
                   a.verified_status, a.verifications, a.wikidata_id, a.wikidata_sitelinks,
                   a.wikipedia_title, a.wikipedia_views_30d, a.institution_name,
                   a.institution_score, a.institution_confidence, a.institution_method,
                   a.institution_role, af.org_name, af.role, af.kind AS affiliation_kind,
                   af.method, af.confidence, af.confirmed,
                   i.domains AS affiliation_domains, i.verifier_did AS affiliation_verifier_did,
                   legacy.domains AS legacy_domains, legacy.verifier_did AS legacy_verifier_did,
                   CASE WHEN o.weight_locked = 1 THEN o.weight
                        ELSE MAX(COALESCE(o.weight, 0.7), COALESCE(i.weight, 0))
                    END AS org_weight
                   {arrivals_column}
              FROM follower_state fs JOIN actors a USING (did)
                   {arrivals_join}
              LEFT JOIN affiliations af USING (did)
              LEFT JOIN organisations o ON o.id = af.org_id
              LEFT JOIN institutions i ON i.name = af.org_name
              LEFT JOIN institutions legacy ON legacy.name = a.institution_name
             WHERE {_VISIBLE} {state_filter}
             ORDER BY a.did, af.org_name COLLATE NOCASE, af.id""",
        parameters,
    ) as cursor:
        rows = await cursor.fetchall()

    people = []
    for _, matches in groupby(rows, key=lambda row: row["did"]):
        affiliations = list(matches)
        person = affiliations[0]
        reasons = _public_reasons(person, affiliations)
        if reasons:
            people.append((person, reasons))
    return people


def _standing(person: Row, reasons: list[_Reason]) -> dict:
    return {**_person(person), "reason": reasons[0].text, "reason_kind": reasons[0].kind,
            "other_reasons": [reason.text for reason in reasons[1:]]}


async def important_followers_summary(limit: int = 5, *, offset: int = 0) -> dict:
    """Return a page and the full count of qualifying visible current followers."""
    people = await _public_people()
    people.sort(key=lambda item: (tuple(-value for value in item[1][0].rank),
                                  _name_order(_person(item[0]))))
    return {"total": len(people),
            "rows": [_standing(person, reasons) for person, reasons in people[offset:offset + limit]]}


async def important_arrivals(start: datetime, end: datetime) -> list[dict]:
    """Find observed follow and return events in [start, end), newest first.

    Use currently stored evidence for the person. An event stays observable
    after the person stops following, unless the person has been hidden.
    """
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValueError("Arrival bounds must include a time zone")
    start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    if start >= end:
        return []

    arrivals = []
    for person, reasons in await _public_people((start, end)):
        standing = _standing(person, reasons)
        for event in json.loads(person["arrivals"]):
            try:
                detected_at = datetime.fromisoformat(event["detected_at"])
                if detected_at.tzinfo is None:
                    detected_at = detected_at.replace(tzinfo=timezone.utc)
                detected_at = detected_at.astimezone(timezone.utc)
            except (ValueError, OverflowError):
                continue
            if start <= detected_at < end:
                arrivals.append({**standing, **event, "detected_at": detected_at})
    return sorted(arrivals, key=lambda row: (row["detected_at"], row["id"]), reverse=True)


async def in_your_circles(circle: str | None = None) -> tuple[list[dict], list[dict]]:
    """List confirmed memberships in active circles among visible current followers."""
    db = await store.connect()
    async with db.execute(
        f"""SELECT a.did, a.handle, a.display_name, g.name, g.slug
              FROM follower_state fs JOIN actors a USING (did)
              JOIN group_members m USING (did) JOIN groups g ON g.id = m.group_id
             WHERE {_VISIBLE} AND fs.is_current = 1 AND g.archived_at IS NULL AND m.confirmed = 1
             ORDER BY g.name COLLATE NOCASE, g.slug""",
        _visibility_parameters(),
    ) as cursor:
        memberships = await cursor.fetchall()

    people = {}
    circles = {}
    for membership in memberships:
        group = {"name": membership["name"], "slug": membership["slug"]}
        circles[group["slug"]] = group
        person = people.setdefault(membership["did"], {**_person(membership), "circles": []})
        person["circles"].append(group)
    rows = [person for person in people.values()
            if circle is None or any(group["slug"] == circle for group in person["circles"])]
    rows.sort(key=lambda row: (-len(row["circles"]), _name_order(row)))
    return rows, list(circles.values())
