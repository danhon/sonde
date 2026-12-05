from dataclasses import replace
from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

from sonde.affiliations import Affiliation
from sonde.config import settings
from sonde.web.app import TEMPLATES
from tests.fakes import actor, verified


async def follower(db, name, *, profile=None, **fields):
    did = f"did:plc:{name}"
    profile = profile or actor(did, displayName=name.title(), **fields)
    await db.upsert_actor(profile)
    await db.apply_detailed_profile(did, profile)
    await db.mark_seen(did, 1, backfilled=True)
    return did


async def test_public_standing_uses_strongest_reason_across_the_current_audience(db):
    from sonde.db.important_followers import important_followers_summary

    press = await follower(db, "press", followersCount=12_000, followsCount=400)
    recognized = await follower(db, "recognized", followersCount=8)
    reach = await follower(db, "reach", followersCount=65_000, followsCount=60_000)
    await follower(db, "checkmark", profile=verified("did:plc:checkmark"))
    await follower(db, "unmatched")
    former = await follower(db, "former", followersCount=110_000)
    await db.mark_departed([former], "unfollow")
    hidden = await follower(db, "hidden", followersCount=110_000)
    await db.set_ignored(hidden, True)
    conn = await db.connect()
    await conn.execute("""UPDATE actors SET institution_name = 'City Record',
                          institution_method = 'corroborated', institution_confidence = .95,
                          institution_score = .87 WHERE did = ?""", (press,))
    await conn.execute("""UPDATE actors SET wikidata_id = 'Q123', wikidata_sitelinks = 12
                          WHERE did = ?""", (recognized,))
    await conn.execute("""UPDATE actors SET wikidata_sitelinks = 50, influence_score = 100
                          WHERE did = 'did:plc:unmatched'""")
    await db.commit()

    summary = await important_followers_summary(limit=2)
    assert summary["total"] == 3
    assert [(r["did"], r["reason_kind"]) for r in summary["rows"]] == [
        (press, "institution"), (reach, "reach"),
    ]
    assert summary["rows"][0]["reason"] == "Affiliation with City Record corroborated"
    assert summary["rows"][0]["detail_url"] == f"/followers/{press}"
    assert summary["rows"][1]["reason"] == "65,000 Bluesky followers"
    summary = await important_followers_summary()
    assert summary["rows"][2]["reason"] == "Wikidata links to 12 Wikimedia pages"


async def test_supported_roles_and_legacy_conflicts_use_the_stored_evidence(db):
    from sonde.db.important_followers import important_followers_summary

    claimed = await follower(db, "claim", profile=verified("did:plc:claim"))
    reviewed = await follower(db, "reviewed")
    domain = await follower(db, "domain", handle="person.paper.example")
    invalid = await follower(db, "invalid")
    former = await follower(db, "past")
    rejected = await follower(db, "rejected")
    for did, kind, method, role, confidence in (
        (claimed, "leadership", "claimed", "Editor in chief", .85),
        (reviewed, "leadership", "claimed", "Editor in chief", .40),
        (domain, "leadership", "domain", "Editor in chief", .95),
        (invalid, "employment", "attested", None, 1.0),
        (former, "former", "corroborated", "Former editor", 1.0),
        (rejected, "employment", "corroborated", "Editor", 1.0),
    ):
        await db.save_affiliations(did, [Affiliation(
            org_name="City Record", kind=kind, method=method, role=role, confidence=confidence,
        )])
    conn = await db.connect()
    await conn.execute("UPDATE organisations SET weight = .96 WHERE name = 'City Record'")
    await conn.execute("INSERT INTO institutions (name, domains) VALUES (?, ?)",
                       ("City Record", '["paper.example"]'))
    await conn.execute("UPDATE affiliations SET confirmed = 1 WHERE did = ?", (reviewed,))
    await conn.execute("UPDATE affiliations SET confirmed = 0 WHERE did = ?", (rejected,))
    await conn.execute("UPDATE actors SET verified_status = 'invalid' WHERE did = ?", (invalid,))
    await conn.execute("""UPDATE actors SET institution_name = 'City Record',
                          institution_method = 'corroborated', institution_confidence = .95,
                          institution_score = .99 WHERE did IN (?, ?)""", (former, rejected))
    await db.commit()

    assert {r["did"]: r["reason"] for r in (await important_followers_summary())["rows"]} == {
        reviewed: "Editor in chief at City Record · confirmed",
        domain: "Profile uses City Record’s domain",
    }

    await db.upsert_actor(actor(domain, handle="personal.example"))
    await db.commit()
    assert [r["did"] for r in (await important_followers_summary())["rows"]] == [reviewed]


async def test_wikidata_position_can_qualify_without_large_reach_or_famous_employer(db):
    from sonde.db.important_followers import important_followers_summary

    director = await follower(db, "director", followersCount=400)
    ordinary = await follower(db, "ordinary", followersCount=400)
    await db.save_affiliations(director, [Affiliation(
        org_name="Executive director of City Library", kind="leadership", method="wikidata",
        role="Executive director of City Library", confidence=.97,
        source_url="https://www.wikidata.org/wiki/Q111",
    )])
    await db.save_affiliations(ordinary, [Affiliation(
        org_name="Suburban Library", kind="employment", method="wikidata", confidence=.97,
        source_url="https://www.wikidata.org/wiki/Q112",
    )])
    await db.commit()

    row, = (await important_followers_summary())["rows"]
    assert row["did"] == director
    assert row["reason"] == "Wikidata records the role Executive director of City Library"


async def test_invalid_institutional_issuer_is_not_rescued_by_a_valid_bluesky_check(db):
    from sonde.db.important_followers import important_followers_summary

    did = "did:plc:mixedverification"
    profile = verified(did)
    profile["verification"]["verifications"].append({"issuerHandle": "city.example", "isValid": False})
    await follower(db, "mixedverification", profile=profile)
    await db.save_affiliations(did, [Affiliation(
        org_name="City Record", kind="employment", method="attested", confidence=1.0,
    )])
    conn = await db.connect()
    await conn.execute("INSERT INTO institutions (name, weight, domains) VALUES (?, ?, ?)",
                       ("City Record", .97, '["city.example"]'))
    await conn.execute("""UPDATE actors SET institution_name = 'City Record',
                          institution_method = 'attested', institution_confidence = 1.0,
                          institution_score = .97 WHERE did = ?""", (did,))
    await db.commit()

    assert (await important_followers_summary())["total"] == 0


async def test_arrivals_include_returns_use_actual_timestamp_bounds_and_respect_visibility(db, monkeypatch):
    from sonde.db import important_followers

    monkeypatch.setattr(important_followers, "settings", replace(settings, respect_no_unauthenticated=True))
    backfilled = await follower(db, "imported", followersCount=20_000)
    person = await follower(db, "person", followersCount=20_000)
    hidden = await follower(db, "hidden", followersCount=20_000)
    await db.set_ignored(hidden, True)
    private = await follower(db, "private", followersCount=20_000,
                             labels=[{"val": "!no-unauthenticated"}])
    await db.mark_departed([person], "unfollow")
    conn = await db.connect()
    await conn.executemany("INSERT INTO follow_events (did, event, detected_at) VALUES (?, ?, ?)", [
        (person, "followed", "2026-12-01T00:00:00+00:00"),
        (person, "returned", "2026-12-01T15:00:00-08:00"),
        (person, "returned", "2026-12-01T23:59:59.999999Z"),
        (person, "departed", "2026-12-01T22:00:00Z"),
        (person, "followed", "2026-11-30T23:59:59.999999Z"),
        (person, "returned", "2026-12-02T00:00:00Z"),
        (hidden, "followed", "2026-12-01T01:00:00Z"),
        (private, "followed", "2026-12-01T01:00:00Z"),
    ])
    await conn.execute("UPDATE follower_state SET first_seen_at = '2026-12-01T10:00:00Z' WHERE did = ?",
                       (backfilled,))
    await db.commit()

    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    end = datetime(2026, 12, 2, tzinfo=timezone.utc)
    rows = await important_followers.important_arrivals(start, end)
    assert [(r["did"], r["detected_at"], r["reason"]) for r in rows] == [
        (person, datetime(2026, 12, 1, 23, 59, 59, 999999, tzinfo=timezone.utc), "20,000 Bluesky followers"),
        (person, datetime(2026, 12, 1, 23, 0, tzinfo=timezone.utc), "20,000 Bluesky followers"),
        (person, start, "20,000 Bluesky followers"),
    ]
    summary = await important_followers.important_followers_summary()
    assert [r["did"] for r in summary["rows"]] == [backfilled]


async def test_report_keeps_confirmed_circle_members_out_of_public_standing(db):
    from sonde.web.important_followers import create_router

    public = await follower(db, "public", followersCount=40_000)
    in_circle = await follower(db, "confirmed")
    guessed = await follower(db, "guessed")
    archived = await follower(db, "archived")
    await db.create_group("Civic tech")
    await db.create_group("Old circle")
    await db.tag_actor("civic-tech", in_circle)
    await db.tag_actor("civic-tech", guessed)
    await db.tag_actor("old-circle", archived)
    await db.archive_group("old-circle")
    conn = await db.connect()
    await conn.execute("UPDATE group_members SET confirmed = NULL, tier = 'propagation' WHERE did = ?",
                       (guessed,))
    await db.commit()
    app = FastAPI()
    app.include_router(create_router(TEMPLATES))

    with TestClient(app) as client:
        response = client.get("/important-followers")
        assert response.status_code == 200
        assert f'href="/followers/{public}"' in response.text
        assert "40,000 Bluesky followers" in response.text
        assert f"/followers/{in_circle}" not in response.text

        response = client.get("/important-followers", params={"view": "circles"})
        assert [row["did"] for row in response.context["rows"]] == [in_circle]
        assert 'href="/circles?slug=civic-tech"' in response.text
        assert f"/followers/{guessed}" not in response.text
        assert f"/followers/{archived}" not in response.text

        response = client.get("/important-followers", params={"view": "arrivals"})
        assert response.status_code == 200
        assert "No important arrivals detected in the last 30 days." in response.text
