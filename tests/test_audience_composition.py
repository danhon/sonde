"""Counts, classifications and evidence in the personal audience composition report."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from html import unescape
import json
import re

from httpx import ASGITransport, AsyncClient
import pytest

from sonde.config import settings
from sonde.db import store
from sonde.web.app import create_app

NOW = datetime(2026, 10, 1, 12, tzinfo=UTC)


def stamp(days, hours=0):
    return (NOW + timedelta(days=days, hours=hours)).isoformat()


async def person(name, bio=None, *, first_seen=-90, followed_at=None, backfilled=True,
                 current=True, ignored=False, labels=None, occupations=(), handle=None):
    did = f"did:plc:{name}"
    await store.upsert_actor({
        "did": did, "handle": handle or f"{name}.example.com", "displayName": name.title(),
        "description": bio, "labels": [{"val": label} for label in labels or ()],
    })
    conn = await store.connect()
    await conn.execute("""
        INSERT INTO follower_state (did, is_current, backfilled, first_seen_at,
                                    last_seen_at, followed_at, ignored_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (did, current, backfilled, stamp(first_seen), stamp(0), followed_at,
              stamp(-2) if ignored else None))
    if occupations:
        await conn.execute("""
            UPDATE actors SET wikidata_id = 'Q123', wikidata_occupations = ? WHERE did = ?
            """, (json.dumps(occupations), did))
    await conn.commit()
    return did


async def event(did, kind, when):
    conn = await store.connect()
    await conn.execute("INSERT INTO follow_events (did, event, detected_at) VALUES (?, ?, ?)",
                       (did, kind, when))
    await conn.commit()


async def circle_member(slug, did, *, status, tier="manual"):
    conn = await store.connect()
    await conn.execute("""
        INSERT INTO group_members (group_id, did, tier, confidence, evidence, confirmed, created_at)
        SELECT id, ?, ?, 0.9, ?, ?, ? FROM groups WHERE slug = ?
        """, (did, tier, "Recorded Circle membership evidence", status, stamp(-8), slug))
    await conn.commit()


async def affiliation(did, name, *, kind="employment", role=None, method="corroborated",
                      confidence=.95, confirmed=None, note="Recorded institutional evidence"):
    conn = await store.connect()
    org_id = await store.upsert_organisation(name)
    await conn.execute("""
        INSERT INTO affiliations (did, org_id, org_name, kind, role, method, confidence,
                                  note, source_url, confirmed, first_seen_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (did, org_id, name, kind, role, method, confidence, note,
              "https://institution.example.com/people", confirmed, stamp(-8)))
    await conn.commit()


async def legacy_affiliation(did, method="attested", confidence=1.0):
    conn = await store.connect()
    await conn.execute("""
        UPDATE actors SET institution_name = 'City Record', institution_method = ?,
                          institution_confidence = ?, institution_role = 'Editor'
         WHERE did = ?
        """, (method, confidence, did))
    await conn.commit()


@pytest.fixture
async def client(db, monkeypatch):
    from sonde.db import audience_composition

    monkeypatch.setattr(audience_composition, "utc_now", lambda: NOW)
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as c:
        yield c


def evidence_people(response):
    assert response.status_code == 200
    return set(re.findall(r'href="/followers/(did:plc:[^"]+)"', response.text))


def group_count(response, lens, key, cohort="all"):
    assert response.status_code == 200
    prefix = rf'/audience-composition/{lens}\?group={key}'
    suffix = rf'&amp;cohort={cohort}' if cohort != "all" else ""
    count = re.search(rf'href="({prefix}{suffix})"[^>]*>\s*([\d,]+)\b', response.text)
    assert count, response.text
    return unescape(count[1]), int(count[2].replace(",", ""))


async def test_occupation_coverage_counts_distinct_people_and_requires_evidence_of_work(client):
    both = await person("both", "Investigative journalist and senior software engineer")
    reporter = await person("byline", occupations=("reporter",))
    researcher = await person("research", "I work as a climate researcher.")
    await person("reader", "I follow journalists and like to talk with a researcher.")
    await person("hiring", "Hiring software engineers and a designer.")
    await person("pastwork", "I’m a former journalist who works with engineers.", occupations=("journalist",))
    await person("employeronly", "News Department, Example Daily")
    await affiliation("did:plc:employeronly", "Example Daily")
    await store.create_group("Journalists")
    await circle_member("journalists", "did:plc:employeronly", status=1, tier="propagation")
    await person("speculative", "Journalist fan")
    await person("design", "I'm a UX designer and a cat person.")
    await person("unclassified")

    from sonde.db import audience_composition

    summary = await audience_composition.summary()
    assert summary["total"] == 10
    occupations = next(lens for lens in summary["lenses"] if lens["key"] == "occupations")
    assert occupations["classified"] == 4
    assert occupations["leading"] == {"label": "Journalists", "count": 2, "key": "journalists"}

    overview = await client.get("/audience-composition")
    url, count = group_count(overview, "occupations", "journalists")
    assert count == 2
    assert re.search(rf'href="{re.escape(url)}"[^>]*>2</a>\s*<span[^>]*>20\.0%</span>', overview.text)
    assert re.search(r'href="/audience-composition/occupations"[^>]*>4</a>\s*<span[^>]*>40\.0%</span>', overview.text)
    journalists = await client.get(url)
    assert evidence_people(journalists) == {both, reporter}
    assert "Investigative journalist" in journalists.text
    assert "Wikidata occupation" in journalists.text
    assert "https://www.wikidata.org/wiki/Q123" in journalists.text
    assert evidence_people(await client.get("/audience-composition/occupations?group=engineers")) == {both}
    assert evidence_people(await client.get("/audience-composition/occupations?group=researchers")) == {researcher}
    assert evidence_people(await client.get("/audience-composition/occupations?group=designers")) == {"did:plc:design"}


async def test_institution_counts_group_current_roles_and_isolate_former_and_weak_claims(client):
    member = await person("member")
    former = await person("former")
    weak = await person("weak")
    undated = await person("undated")
    rejected = await person("rejected")
    publication = await person("platform")
    await affiliation(member, "Research & Press", role="Reporter")
    await affiliation(member, "research & press", kind="board", role="Trustee")
    await affiliation(former, "Research & Press", kind="former", role="Former editor")
    await affiliation(weak, "Research & Press", method="claimed", confidence=.4, role="Engineer")
    await affiliation(undated, "Research & Press", method="wikidata", confidence=.7275)
    await affiliation(rejected, "Research & Press", confirmed=0)
    await affiliation(publication, "Substack", kind="own_publication", method="link", confidence=.8)

    from sonde.db import audience_composition

    summary = await audience_composition.summary()
    institutions = next(lens for lens in summary["lenses"] if lens["key"] == "institutions")
    assert institutions["classified"] == 1
    overview = await client.get("/audience-composition")
    url, count = group_count(overview, "institutions", r"Research%20%26%20Press")
    assert count == 1
    detail = await client.get(url)
    assert evidence_people(detail) == {member}
    assert "Reporter" in detail.text and "Trustee" in detail.text
    assert "https://institution.example.com/people" in detail.text
    assert evidence_people(await client.get(url + "&status=former")) == {former}
    suggestions = await client.get(url + "&status=unreviewed")
    assert evidence_people(suggestions) == {weak, undated}
    assert "Unreviewed suggestions" in suggestions.text
    assert evidence_people(await client.get("/audience-composition/institutions?group=Substack&status=unreviewed")) == {publication}
    assert evidence_people(await client.get("/audience-composition/occupations")) == set()


async def test_occupation_roles_with_postfix_past_or_aspirational_qualifiers_are_not_current(client):
    current = await person("bytrade", "Journalist by trade")
    designer = await person("designer", "Journalist in a former life | Designer", occupations=("journalist",))
    await person("careerchange", "Journalist by trade before I left the field")
    await person("hypothetical", "Journalist in another life")
    await person("trainee", "Journalist in training at the City Record")
    await person("inmaking", "Journalist in the making")
    await person("atheart", "Journalist at heart")
    in_london = await person("london", "Journalist in London")

    journalists = await client.get("/audience-composition/occupations?group=journalists")
    assert evidence_people(journalists) == {current, in_london}
    designers = await client.get("/audience-composition/occupations?group=designers")
    assert evidence_people(designers) == {designer}


async def test_only_reviewed_memberships_in_active_circles_contribute_to_coverage(client):
    member = await person("member")
    suggestion = await person("suggestion")
    rejected = await person("rejected")
    archived = await person("archived")
    for name in ("Design", "Local", "Archived"):
        await store.create_group(name)
    await circle_member("design", member, status=1, tier="propagation")
    await circle_member("local", member, status=1)
    await circle_member("archived", archived, status=1)
    await circle_member("design", suggestion, status=None, tier="propagation")
    await circle_member("design", rejected, status=0)
    conn = await store.connect()
    await conn.execute("UPDATE groups SET archived_at = ? WHERE slug = 'archived'", (stamp(-1),))
    await conn.commit()

    from sonde.db import audience_composition

    summary = await audience_composition.summary()
    circles = next(lens for lens in summary["lenses"] if lens["key"] == "circles")
    assert circles["classified"] == 1
    overview = await client.get("/audience-composition")
    url, count = group_count(overview, "circles", "design")
    assert count == 1
    assert evidence_people(await client.get(url)) == {member}
    suggestions = await client.get(url + "&status=unreviewed")
    assert evidence_people(suggestions) == {suggestion}
    assert "Recorded Circle membership evidence" in suggestions.text
    assert (await client.get("/audience-composition/circles?group=archived")).status_code == 404


async def test_legacy_institution_matches_fill_gaps_without_overriding_normalized_evidence(client):
    attested = await person("attested")
    verified_claim = await person("verifiedclaim")
    weak = await person("weak")
    former = await person("former")
    rejected = await person("rejected")
    other_institution = await person("otherinstitution")
    normalized = await person("normalized")
    for did in (attested, former, rejected, other_institution, normalized):
        await legacy_affiliation(did)
    conn = await store.connect()
    await conn.execute("UPDATE actors SET verifications = NULL WHERE institution_method = 'attested'")
    await conn.commit()
    await legacy_affiliation(verified_claim, "claimed (verified)", .85)
    await legacy_affiliation(weak, "claimed", .4)
    await affiliation(former, "City Record", kind="former")
    await affiliation(rejected, "city record", confirmed=0)
    await affiliation(normalized, "City Record", method="claimed", confidence=.4)
    await affiliation(other_institution, "Separate Institution")

    overview = await client.get("/audience-composition")
    url, count = group_count(overview, "institutions", r"City%20Record")
    assert count == 3
    detail = await client.get(url)
    assert evidence_people(detail) == {attested, verified_claim, other_institution}
    assert "Recorded institutional match" in detail.text
    assert evidence_people(await client.get(url + "&status=former")) == {former}
    assert evidence_people(await client.get(url + "&status=unreviewed")) == {weak, normalized}


async def test_attested_affiliations_require_the_institutions_own_valid_verification(client):
    normalized = await person("normalizedrevoked")
    legacy = await person("legacyrevoked")
    reviewed = await person("reviewed")
    matched_did = await person("matcheddid")
    matched_domain = await person("matcheddomain")
    rostered = await person("rostered")
    await affiliation(normalized, "City Record", method="attested", confidence=1)
    await legacy_affiliation(legacy)
    await affiliation(reviewed, "City Record", method="attested", confidence=1, confirmed=1)
    await affiliation(matched_did, "City Record", method="attested", confidence=1)
    await affiliation(rostered, "City Record", method="roster", confidence=.95)
    await legacy_affiliation(matched_domain)

    conn = await store.connect()
    await conn.execute("INSERT INTO institutions (name, domains, verifier_did) VALUES (?, ?, ?)",
                       ("City Record", '["city.example"]', "did:plc:cityrecord"))
    other_issuers = [{"issuerHandle": "bsky.app", "isValid": True},
                     {"issuerHandle": "unrelated.example", "isValid": True}]
    for did, institution in (
        (normalized, {"issuerHandle": "city.example", "isValid": False}),
        (legacy, {"issuerHandle": "city.example", "isValid": False}),
        (reviewed, {"issuerHandle": "city.example", "isValid": False}),
        (matched_did, {"issuer": "did:plc:cityrecord", "issuerHandle": "new.example", "isValid": True}),
        (matched_domain, {"issuerHandle": "CITY.EXAMPLE", "isValid": True}),
        (rostered, {"issuerHandle": "city.example", "isValid": True}),
    ):
        await conn.execute("UPDATE actors SET verified_status = 'valid', verifications = ? WHERE did = ?",
                           (json.dumps([institution, *other_issuers]), did))
    await conn.commit()

    detail = await client.get("/audience-composition/institutions?group=City%20Record")
    assert evidence_people(detail) == {reviewed, matched_did, matched_domain, rostered}
    assert "Verified by City Record" in detail.text

    await store.upsert_actor({"did": matched_domain, "handle": "matched.example"})
    await store.upsert_actor({"did": rostered, "handle": "rostered.example"})
    await conn.commit()
    detail = await client.get("/audience-composition/institutions?group=City%20Record")
    assert evidence_people(detail) == {reviewed, matched_did}


async def test_arrival_evidence_and_visibility_are_shared_by_cohorts_and_drilldowns(client, monkeypatch):
    from sonde.db import audience_composition

    monkeypatch.setattr(audience_composition, "settings", replace(settings, respect_no_unauthenticated=True))
    boundary = await person("boundary", "Journalist", followed_at="2026-09-01T05:00:00-07:00")
    exact_before = await person("exactbefore", "Journalist", first_seen=-1, followed_at=stamp(-30, -1))
    returning = await person("returning", "Journalist", followed_at=stamp(-74))
    await event(returning, "departed", stamp(-40))
    await event(returning, "returned", stamp(-4))
    observed = await person("observed", "Journalist", backfilled=False, first_seen=-10)
    await event(observed, "followed", stamp(-10))
    old_baseline = await person("oldbaseline", "Journalist")
    unknown = await person("unknowntiming", "Journalist", first_seen=-20)
    future = await person("future", "Journalist", first_seen=-4, followed_at=stamp(1))
    await person("hidden", "Journalist", ignored=True)
    await person("former", "Journalist", current=False)
    await person("private", "Journalist", labels=["no-unauthenticated"])
    await person("selfhandle", "Journalist", handle="DANHON.COM")
    own_did = await person("selfdid", "Journalist")
    await store.set_meta("subject_did", own_did)

    assert (await audience_composition.summary())["total"] == 7
    overview = await client.get("/audience-composition")
    for cohort, people in (("recent", {boundary, returning, observed}),
                           ("longer", {exact_before, old_baseline}),
                           ("unknown", {unknown, future})):
        url, count = group_count(overview, "occupations", "journalists", cohort)
        assert count == len(people)
        assert evidence_people(await client.get(url)) == people
    recent_people = await client.get("/audience-composition/people?cohort=recent")
    assert evidence_people(recent_people) == {boundary, returning, observed}
    assert "Follow record" in recent_people.text and "Return observed" in recent_people.text
    assert "Arrival observed" in recent_people.text
    monkeypatch.setattr(audience_composition, "settings", replace(settings, respect_no_unauthenticated=False))
    assert (await audience_composition.summary())["total"] == 8
