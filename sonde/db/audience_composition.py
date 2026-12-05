"""Evidence and rosters for the operator's visible, current audience."""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import json
import re
from urllib.parse import urlsplit

from sonde.affiliations import CLAIMED_VERIFIED, kind_from_role
from sonde.config import settings
from sonde.db import store
from sonde.institutions import attestation_evidence, institution_domain_matches

LENSES = {"occupations": "Occupations", "institutions": "Institutions", "circles": "Circles"}
COHORTS = {
    "all": "Visible audience",
    "recent": "Last 30 days",
    "longer": "Longer-standing",
    "unknown": "Arrival timing unknown",
}

# Require a job title in a structured source or a direct self-description. The
# Circles classifier also uses topics, domains, affiliations and graph overlap,
# none of which by themselves identify what someone does for work.
OCCUPATIONS = {
    "journalists": (
        "Journalists",
        r"(?:(?:investigative|political|science|tech|technology|sports|broadcast|freelance|"
        r"data|business|news|staff|local|independent|award-winning)\s+)*"
        r"(?:journalist|reporter|correspondent|columnist|photojournalist|news presenter|"
        r"news editor|editor[- ]in[- ]chief|bureau chief)",
    ),
    "engineers": (
        "Engineers",
        r"(?:(?:senior|staff|principal|lead|junior|front[- ]?end|back[- ]?end|full[- ]stack|"
        r"software|computer|security|site reliability|data|civil|electrical|mechanical|"
        r"audio|cloud|platform|systems)\s+)*(?:engineer|software developer|programmer)",
    ),
    "researchers": (
        "Researchers",
        r"(?:(?:senior|staff|principal|lead|independent|postdoctoral|academic|clinical|climate|"
        r"design|user|UX|policy|AI|security|machine learning)\s+)*"
        r"(?:researcher|research scientist|research fellow|scientist)",
    ),
    "designers": (
        "Designers",
        r"(?:(?:senior|staff|principal|lead|junior|independent|freelance|UX|UI|product|graphic|"
        r"industrial|interaction|visual|service|type|game|web|motion)\s+)*(?:designer|design lead)",
    ),
}
ROLE_PREFIX = r"(?:(?:i(?:\s+am|['’]m|\s+work as)|working as|currently|now)\s+)*(?:(?:an?|the)\s+)?"
NONCURRENT_ROLE_END = (
    r"(?:\s+in\s+(?:another|(?:a|my)\s+(?:former|past|previous))\s+life\b"
    r"|\s+in\s+(?:training|the\s+making)\b|\s+at\s+heart\b"
    r"|\s+(?:by trade\s+)?(?:formerly|previously|before I|until\s+\d{4})\b"
    r"|\s*\(\s*(?:former(?:ly)?|retired)\s*\))"
)
ROLE_END = rf"(?={NONCURRENT_ROLE_END}|\s+(?:at|for|with|in|by trade|covering|speciali[sz]ing|based|who)\b|\s*@|[.!?]?\s*$)"
NONCURRENT_ROLE_SUFFIX = re.compile(NONCURRENT_ROLE_END, re.IGNORECASE)
ROLE_PATTERNS = {
    key: re.compile(rf"^{ROLE_PREFIX}(?:{pattern}){ROLE_END}", re.IGNORECASE)
    for key, (_, pattern) in OCCUPATIONS.items()
}
ROLE_SEPARATORS = re.compile(r"\s*(?:[|;\n•·]+|[.!?]\s+)\s*")
TITLE_SEPARATORS = re.compile(r"\s*(?:,|\s[/&]\s|\sand\s)\s*", re.IGNORECASE)
FORMER_PREFIX = re.compile(
    rf"^(?:i\s+(?:was|used to be)\s+(?:an?\s+)?|{ROLE_PREFIX}(?:ex[- ]|"
    r"(?:not an?|former|previously(?: a)?|retired|aspiring|wannabe|recovering)\s+))",
    re.IGNORECASE,
)
PRESENT_PREFIX = re.compile(r"^(?:i(?:\s+(?:am|work as)|['’]m)|now|currently)\s+", re.IGNORECASE)
SUPPORTED_AFFILIATION_METHODS = {"attested", "domain", "roster", "wikidata", "corroborated", "claimed"}


@dataclass(frozen=True)
class Evidence:
    source: str
    text: str = ""
    url: str | None = None


@dataclass
class Group:
    key: str
    label: str
    supported: dict[str, list[Evidence]] = field(default_factory=dict)
    former: dict[str, list[Evidence]] = field(default_factory=dict)
    unreviewed: dict[str, list[Evidence]] = field(default_factory=dict)

    def add(self, did: str, status: str, evidence: Evidence) -> None:
        roster = getattr(self, status)
        sources = roster.setdefault(did, [])
        if evidence not in sources:
            sources.append(evidence)


@dataclass
class Composition:
    people: dict[str, dict] = field(default_factory=dict)
    groups: dict[str, dict[str, Group]] = field(default_factory=lambda: {key: {} for key in LENSES})
    since: datetime | None = None

    def add(self, lens: str, key: str, label: str, did: str, status: str, evidence: Evidence) -> None:
        identity = _group_identity(lens, key)
        group = self.groups[lens].get(identity)
        if group is None:
            group = self.groups[lens][identity] = Group(key, label)
        group.add(did, status, evidence)

    def group(self, lens: str, key: str) -> Group | None:
        return self.groups.get(lens, {}).get(_group_identity(lens, key))

    def coverage(self, lens: str) -> dict[str, list[tuple[str, Evidence]]]:
        covered: dict[str, list[tuple[str, Evidence]]] = {}
        for group in self.groups[lens].values():
            for did, evidence in group.supported.items():
                covered.setdefault(did, []).extend((group.label, item) for item in evidence)
        return covered

    def count(self, dids: Iterable[str]) -> dict[str, int]:
        totals = Counter(self.people[did]["cohort"] for did in dids)
        return {"all": sum(totals.values()), **{key: totals[key] for key in COHORTS if key != "all"}}


def _group_identity(lens: str, key: str) -> str:
    return key.casefold() if lens == "institutions" else key


def utc_now() -> datetime:
    return datetime.now(UTC)


def _moment(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw)
        return moment.astimezone(UTC) if moment.tzinfo else moment.replace(tzinfo=UTC)
    except (ValueError, OverflowError):
        return None


def _arrival(row, now: datetime, cutoff: datetime) -> tuple[str, str, datetime | None]:
    """Use a current follow record, a captured transition, or an observation bound."""
    exact = _moment(row["followed_at"])
    first_seen = _moment(row["first_seen_at"])
    departure = _moment(row["last_departure"])
    movement = _moment(row["movement_at"])
    returned = row["movement"] == "returned"
    if (exact and exact <= now and (not departure or exact > departure)
            and (not returned or not first_seen or exact > first_seen)):
        return ("recent" if exact >= cutoff else "longer"), "Follow record", exact
    if movement and movement <= now and row["movement"] in store.ARRIVALS:
        return ("recent" if movement >= cutoff else "longer"), (
            "Return observed" if returned else "Arrival observed"
        ), movement
    if first_seen and first_seen < cutoff and not departure:
        return "longer", "Present by", first_seen
    return "unknown", "First seen" if first_seen and first_seen <= now else "", (
        first_seen if first_seen and first_seen <= now else None
    )


def _source_url(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
        if parts.scheme == "https" and parts.hostname:
            return raw
    except ValueError:
        pass
    return None


def _strings(raw: str | None) -> list[str]:
    try:
        values = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return [value for value in values if isinstance(value, str)] if isinstance(values, list) else []


def _bio_titles(bio: str) -> tuple[dict[str, list[str]], set[str]]:
    current: dict[str, list[str]] = {}
    excluded: set[str] = set()
    for clause in ROLE_SEPARATORS.split(bio):
        current_list = False
        for index, phrase in enumerate(TITLE_SEPARATORS.split(clause.strip())):
            phrase = phrase.strip()
            past = FORMER_PREFIX.match(phrase)
            if past:
                excluded.update(key for key, pattern in ROLE_PATTERNS.items()
                                if pattern.match(phrase[past.end():]))
                current_list = False
            elif index == 0 or current_list or PRESENT_PREFIX.match(phrase):
                current_list = False
                for key, pattern in ROLE_PATTERNS.items():
                    title = pattern.match(phrase)
                    if title is None:
                        continue
                    if NONCURRENT_ROLE_SUFFIX.match(phrase[title.end():]):
                        excluded.add(key)
                    else:
                        current.setdefault(key, []).append(phrase)
                        current_list = True
    return current, excluded - current.keys()


def _add_occupations(report: Composition, row, affiliations: list[dict]) -> None:
    did = row["did"]
    profile = f"https://bsky.app/profile/{did}"
    bio_roles, excluded = _bio_titles(row["description"] or "")
    for key, phrases in bio_roles.items():
        for phrase in phrases:
            report.add("occupations", key, OCCUPATIONS[key][0], did, "supported",
                       Evidence("Profile bio", phrase, profile))

    qid = row["wikidata_id"] or ""
    wikidata = f"https://www.wikidata.org/wiki/{qid}" if re.fullmatch(r"Q[1-9][0-9]*", qid) else None
    roles = [
        *(Evidence("Wikidata occupation", title, wikidata)
          for title in _strings(row["wikidata_occupations"])),
        *(Evidence("Wikidata position", title, wikidata)
          for title in _strings(row["wikidata_positions"])),
    ]
    # Automated affiliation titles can come from a loose match in the bio. Use
    # explicit titles from manually entered or reviewed current affiliations.
    roles.extend(Evidence("Reviewed affiliation role", aff["role"], _source_url(aff["source_url"]))
                 for aff in affiliations if aff["role"] and aff["kind"] != "former"
                 and kind_from_role(aff["role"]) != "former"
                 and (aff["confirmed"] == 1 or aff["method"] == "manual"))
    for role in roles:
        text = role.text.strip()
        for key, pattern in ROLE_PATTERNS.items():
            title = pattern.match(text)
            if key not in excluded and title and not NONCURRENT_ROLE_SUFFIX.match(text[title.end():]):
                report.add("occupations", key, OCCUPATIONS[key][0], did, "supported", role)


def _add_affiliations(report: Composition, row, affiliations: list[dict]) -> None:
    for aff in affiliations:
        name = aff["label"]
        method = aff["method"]
        if method == "wikidata" and aff["role"] == name and not aff["confirmed"]:
            continue  # Position labels also appear in affiliations as synthetic organisation names.
        attestation = ""
        if method in {"attested", "roster"} and aff["confirmed"] != 1:
            attestation = attestation_evidence(name, verified_status=row["verified_status"],
                                               verifications=row["verifications"], domains=aff["domains"],
                                               verifier_did=aff["verifier_did"], require_current=method == "roster")
            if method == "attested" and not attestation:
                continue
        method_supported = (method in SUPPORTED_AFFILIATION_METHODS
                            and (method != "roster" or attestation)
                            and (method != "domain" or institution_domain_matches(row["handle"], aff["domains"])))
        supported = (aff["confirmed"] == 1 or method == "manual"
                     or (method_supported and aff["confidence"] >= CLAIMED_VERIFIED))
        kind = "former" if kind_from_role(aff["role"]) == "former" else aff["kind"]
        status = ("former" if kind == "former" else "supported") if supported else "unreviewed"
        source_method = "Operator confirmed" if aff["confirmed"] == 1 else method.capitalize()
        source = f"{kind.replace('_', ' ').capitalize()} · {source_method}"
        text = " · ".join(part for part in (aff["role"], aff["note"], attestation) if part)
        report.add("institutions", name, name, row["did"], status,
                   Evidence(source, text, _source_url(aff["source_url"])))


def _legacy_affiliation(row, affiliations: list[dict]) -> dict | None:
    """Use the saved Bluesky match when the institution has no newer evidence row."""
    name = row["institution_name"]
    match_method = row["institution_method"] or ""
    method = match_method.partition(" ")[0]
    if not name or method not in SUPPORTED_AFFILIATION_METHODS:
        return None
    if any(name.casefold() in (aff["label"].casefold(), aff["org_name"].casefold())
           for aff in affiliations):
        return None
    role = row["institution_role"]
    return {"label": name, "method": method, "confidence": row["institution_confidence"] or 0,
            "confirmed": None, "domains": row["legacy_domains"], "verifier_did": row["legacy_verifier_did"],
            "kind": kind_from_role(role), "role": role,
            "note": f"Recorded institutional match · {match_method}",
            "source_url": f"https://bsky.app/profile/{row['did']}"}


# Keep audience, affiliations and memberships on one SQLite snapshot. Correlated
# lookups use the DID indexes and avoid multiplying affiliations by memberships.
AUDIENCE_SQL = """
    SELECT a.did, a.handle, a.display_name, a.avatar_url, a.verified_status, a.verifications,
           a.description, a.wikidata_id, a.wikidata_occupations, a.wikidata_positions,
           a.institution_name, a.institution_method, a.institution_confidence, a.institution_role,
           legacy.domains AS legacy_domains, legacy.verifier_did AS legacy_verifier_did,
           (COALESCE(a.labels, '') LIKE '%no-unauthenticated%') AS is_private,
           fs.followed_at, fs.first_seen_at,
           (SELECT json_group_array(json_object(
                  'label', COALESCE(o.name, f.org_name), 'org_name', f.org_name,
                  'role', f.role, 'kind', f.kind,
                  'method', f.method, 'confidence', f.confidence, 'note', f.note,
                  'source_url', f.source_url, 'confirmed', f.confirmed,
                  'domains', i.domains, 'verifier_did', i.verifier_did))
              FROM affiliations f LEFT JOIN organisations o ON o.id = f.org_id
              LEFT JOIN institutions i ON i.id = (
                   SELECT known.id FROM institutions known
                    WHERE known.name = COALESCE(o.name, f.org_name) COLLATE NOCASE
                    ORDER BY known.id LIMIT 1)
             WHERE f.did = a.did) AS affiliations,
           (SELECT json_group_array(json_object(
                  'key', g.slug, 'label', g.name, 'tier', m.tier, 'text', m.evidence,
                  'source_url', m.source_url, 'confirmed', m.confirmed))
              FROM group_members m JOIN groups g ON g.id = m.group_id
             WHERE m.did = a.did AND g.archived_at IS NULL AND m.confirmed IS NOT 0) AS circles,
           e.event AS movement, e.detected_at AS movement_at,
           (SELECT d.detected_at FROM follow_events d
             WHERE :now IS NOT NULL AND d.did = a.did AND d.event = 'departed'
               AND julianday(d.detected_at) <= julianday(:now)
             ORDER BY julianday(d.detected_at) DESC, d.id DESC LIMIT 1) AS last_departure
      FROM follower_state fs JOIN actors a USING (did)
      LEFT JOIN institutions legacy ON legacy.id = COALESCE(
           (SELECT id FROM institutions WHERE id = a.institution_id),
           (SELECT id FROM institutions WHERE name = a.institution_name COLLATE NOCASE ORDER BY id LIMIT 1))
      LEFT JOIN follow_events e ON e.id = (
           SELECT movement.id FROM follow_events movement
            WHERE :now IS NOT NULL AND movement.did = a.did
              AND movement.event IN ('followed', 'returned', 'departed')
              AND julianday(movement.detected_at) <= julianday(:now)
            ORDER BY julianday(movement.detected_at) DESC, movement.id DESC LIMIT 1)
     WHERE fs.is_current = 1 AND fs.ignored_at IS NULL
       AND (:respect_opt_out = 0 OR COALESCE(a.labels, '') NOT LIKE '%no-unauthenticated%')
       AND a.handle COLLATE NOCASE IS NOT :actor AND a.did IS NOT :actor
       AND a.did IS NOT (SELECT value FROM meta WHERE key = 'subject_did')
     ORDER BY COALESCE(NULLIF(a.display_name, ''), a.handle, a.did) COLLATE NOCASE, a.did
"""


async def load(*, with_arrivals: bool = True) -> Composition:
    now = utc_now()
    cutoff = now - timedelta(days=30)
    report = Composition(since=cutoff if with_arrivals else None)
    db = await store.connect()
    async with db.execute(AUDIENCE_SQL, {
        "now": now.isoformat() if with_arrivals else None,
        "actor": settings.actor, "respect_opt_out": settings.respect_no_unauthenticated,
    }) as cursor:
        rows = await cursor.fetchall()
    for row in rows:
        did = row["did"]
        cohort, arrival_source, arrival_at = _arrival(row, now, cutoff) if with_arrivals else ("unknown", "", None)
        report.people[did] = {key: row[key] for key in (
            "did", "handle", "display_name", "avatar_url", "verified_status", "is_private",
        )} | {"cohort": cohort, "arrival_source": arrival_source, "arrival_at": arrival_at}
        saved_affiliations = json.loads(row["affiliations"])
        affiliations = [aff for aff in saved_affiliations if aff["confirmed"] != 0]
        _add_occupations(report, row, affiliations)
        if legacy := _legacy_affiliation(row, saved_affiliations):
            affiliations.append(legacy)
        _add_affiliations(report, row, affiliations)
        for membership in json.loads(row["circles"]):
            confirmed = membership["confirmed"] == 1
            source = ("Operator confirmed" if confirmed else "Unreviewed membership")
            tier = membership["tier"].replace('_', ' ').capitalize()
            report.add("circles", membership["key"], membership["label"], did,
                       "supported" if confirmed else "unreviewed",
                       Evidence(f"{source} · {tier}", membership["text"] or "",
                                _source_url(membership["source_url"])))
    return report


async def summary() -> dict:
    """Coverage and the most common supported group per lens for the dashboard."""
    report = await load(with_arrivals=False)
    lenses = []
    for key, label in LENSES.items():
        groups = [group for group in report.groups[key].values() if group.supported]
        leading = min(groups, key=lambda group: (-len(group.supported), group.label.casefold()), default=None)
        lenses.append({"key": key, "label": label, "classified": len(report.coverage(key)),
                       "leading": {"key": leading.key, "label": leading.label,
                                   "count": len(leading.supported)} if leading else None})
    return {"total": len(report.people), "lenses": lenses}
