"""Regression cases from reviewing the snapshot-backed prototype pages."""

from fastapi.testclient import TestClient

from sonde.web.app import create_app


async def test_measurement_window_includes_interrupted_sweep_on_missing_snapshot_day(db):
    conn = await db.connect()
    await conn.executemany(
        """INSERT INTO daily_snapshots (day, followers_tracked, followers_reported)
           VALUES (?, ?, ?)""",
        [("2026-11-01", 90, 100), ("2026-11-20", 98, 112)],
    )
    await conn.execute(
        """INSERT INTO sync_runs (kind, started_at, status)
           VALUES ('full', '2026-11-12T12:00:00Z', 'interrupted')"""
    )
    await conn.commit()
    with TestClient(create_app()) as client:
        response = client.get("/prototypes/measurement", params={"window": "14"})

    days = {row["day"]: row for row in response.context["days"]}
    assert min(days) == "2026-11-07"
    assert days["2026-11-12"]["interrupted"] == 1
    assert days["2026-11-12"]["followers_tracked"] is None
    assert days["2026-11-20"]["gap_step"] is None


async def test_circle_pairs_exclude_unservable_destinations(db):
    for name in ("source-a", "source-b", "serviceable", "gone"):
        await db.upsert_actor({"did": f"did:plc:{name}", "handle": f"{name}.example"})
    await db.replace_my_follows(["did:plc:source-a", "did:plc:source-b"])
    for group, did in (("Design", "did:plc:source-a"), ("Civics", "did:plc:source-b")):
        await db.create_group(group)
        await db.tag_actor(group.lower(), did)
    for name in ("serviceable", "gone"):
        await db.save_known_followers(f"did:plc:{name}", ["did:plc:source-a", "did:plc:source-b"])
    await db.mark_unservable(["did:plc:gone"])
    await db.commit()
    with TestClient(create_app()) as client:
        response = client.get("/prototypes/crossovers", params={"left": "design", "right": "civics"})

    assert [row["did"] for row in response.context["rows"]] == ["did:plc:serviceable"]
    assert response.context["pairs"][0]["total"] == 1


async def test_crossover_deduplicates_sightings_and_needs_two_distinct_current_witnesses(db):
    left, right, common, person = [f"did:plc:{name}" for name in ("left", "right", "common", "person")]
    for did in (left, right, common, person):
        await db.upsert_actor({"did": did, "handle": f"{did.rsplit(':', 1)[1]}.example"})
    await db.mark_seen(person, 0)
    await db.replace_my_follows([left, right, common])
    for name, dids in (("Design", (left, common)), ("Civics", (right, common))):
        await db.create_group(name)
        for did in dids:
            await db.tag_actor(name.lower(), did)
    await db.save_known_followers(person, [left, common])
    await db.store_affinity_edges([(left, person), (right, person), (common, person)])
    with TestClient(create_app()) as client:
        response = client.get("/prototypes/crossovers", params={"left": "design", "right": "civics"})
        row, = response.context["rows"]
        assert (row["left_count"], row["right_count"]) == (1, 1)

    await db.replace_my_follows([left, common])
    await db.commit()
    with TestClient(create_app()) as client:
        response = client.get("/prototypes/crossovers", params={"left": "design", "right": "civics"})
        assert response.context["rows"] == []
