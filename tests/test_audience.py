"""The saved segment workflows against the app and a real SQLite database."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from html import unescape
import re

import pytest
from fastapi.testclient import TestClient

from sonde.config import settings
from sonde.web.app import create_app


@pytest.fixture
async def client(db):
    with TestClient(create_app(), base_url="http://sonde.test", follow_redirects=False) as client:
        yield client


async def follower(db, handle, *, private=False, verified=False, description=""):
    did = f"did:plc:{handle}"
    await db.upsert_actor({
        "did": did, "handle": f"{handle}.example", "description": description,
        "labels": [{"val": "!no-unauthenticated"}] if private else [],
        "verification": {"verifiedStatus": "valid"} if verified else None,
    })
    await db.mark_seen(did, 1)
    await db.commit()
    return did


async def test_sort_headers_reorder_all_filtered_matches_before_paging(db, client):
    for n in range(51):
        await follower(db, f"person-{n:02d}", description="design & research")
    await follower(db, "unrelated")
    params = {"q": "design & research", "order": "handle", "direction": "desc"}

    first = client.get("/audience", params=params)
    second = client.get(first.context["next_url"])

    assert [r["handle"] for r in first.context["rows"]] == [
        f"person-{n:02d}.example" for n in range(50, 0, -1)
    ]
    assert [r["handle"] for r in second.context["rows"]] == ["person-00.example"]
    assert 'aria-sort="descending"' in first.text
    assert 'order=handle&amp;direction=asc&amp;page=1' in second.text


def test_pattern_library_renders_a_sortable_example(client):
    page = client.get("/patterns")

    assert page.status_code == 200
    assert "Pattern library" in page.text
    assert "data-sort-table" in page.text
    assert 'data-sort-type="number"' in page.text


async def test_audience_history_sorts_circles_before_pagination(db, client):
    people = [await follower(db, f"person-{n:02d}") for n in range(41)]
    await db.create_group("Aviation")
    await db.tag_actor("aviation", people[-1])
    day = datetime.now(timezone.utc).date().isoformat()
    params = {"a": day, "b": day, "cohort": "stayed", "order": "circles", "direction": "asc"}

    first = client.get("/prototypes/history", params=params)
    second = client.get("/prototypes/history", params={**params, "page": 2})

    assert first.context["rows"][0]["did"] == people[-1]
    assert first.context["rows"][0]["circles"] == "Aviation"
    assert [row["did"] for row in second.context["rows"]] == [people[-2]]
    assert 'order=circles&amp;direction=desc&amp;page=1' in second.text


async def test_saved_segment_recalculates_membership_and_can_be_updated(db, client):
    active = await follower(db, "active")
    await follower(db, "other")
    await db.create_group("Design")
    await db.tag_actor("design", active)

    saved = client.post("/audience/save", data={"name": "Design team", "circle": "design"})
    assert saved.status_code == 303
    url = saved.headers["location"]
    assert (client.get(url)).context["total"] == 1

    await db.mark_departed([active], "unfollow")
    await db.commit()
    current = client.get(url)
    assert current.context["total"] == 0

    original = current.context["selected"]
    updated = client.post("/audience/save", data={
        "saved": original["id"], "revision": original["revision"],
        "name": "Departed designers", "circle": "design", "state": "former",
    }, follow_redirects=True)
    assert updated.context["selected"]["name"] == "Departed designers"
    assert [r["did"] for r in updated.context["rows"]] == [active]

    stale = client.post("/audience/save", data={
        "saved": original["id"], "revision": original["revision"], "name": "Old tab",
    })
    assert stale.status_code == 409
    removed = client.post("/audience/delete", data={
        "saved": original["id"], "revision": updated.context["selected"]["revision"],
    })
    assert removed.status_code == 303
    assert (client.get(url)).status_code == 404


async def test_activity_requires_both_directions_inside_window_and_respects_visibility(
    db, client, monkeypatch,
):
    monkeypatch.setattr("sonde.db.audience.settings", replace(
        settings, respect_no_unauthenticated=True))
    matched = await follower(db, "recent")
    old = await follower(db, "old")
    hidden = await follower(db, "hidden")
    private = await follower(db, "private", private=True)
    await db.set_ignored(hidden, True)
    now = datetime.now(timezone.utc)
    await db.record_interactions([
        {"did": did, "direction": direction, "kind": "reply",
         "occurred_at": (now - timedelta(days=age)).isoformat().replace("+00:00", "Z")}
        for did in (matched, old, hidden, private)
        for direction, age in (("inbound", 1), ("outbound", 45 if did == old else 1))
    ])

    response = client.get("/audience", params={"activity": "both", "days": 30})
    assert response.status_code == 200
    assert response.context["total"] == 1
    assert [row["did"] for row in response.context["rows"]] == [matched]


async def test_archived_circle_stays_selected_without_broadening_segment(db, client):
    did = await follower(db, "member")
    await db.create_group("Design")
    await db.tag_actor("design", did)
    saved = client.post("/audience/save", data={"name": "Design team", "circle": "design"})
    await db.archive_group("design")

    response = client.get(saved.headers["location"])
    assert response.context["circle_unavailable"]
    assert response.context["total"] == 0
    assert 'value="design" selected' in response.text


async def test_paging_an_edited_segment_preserves_its_current_filters(db, client):
    for n in range(51):
        await follower(db, f"person-{n:02d}", verified=True, description="design_100%")
    await follower(db, "unverified", description="design_100%")
    await follower(db, "wildcard", verified=True, description="designX100extra")
    saved = client.post("/audience/save", data={"name": "All followers"})
    response = client.get(saved.headers["location"], params={
        "saved": saved.headers["location"].split("=")[1],
        "q": "design_100%", "verified": "yes", "order": "handle",
    })
    assert response.context["total"] == 51
    next_page = unescape(re.search(r'href="([^"]+)"[^>]*>Next', response.text).group(1))
    paged = client.get(next_page)
    assert paged.context["total"] == 51
    assert [row["did"] for row in paged.context["rows"]] == ["did:plc:person-50"]


async def test_former_follower_you_still_follow_is_not_mutual(db, client):
    current = await follower(db, "current")
    former = await follower(db, "departed")
    await db.replace_my_follows([current, former])
    await db.mark_departed([former], "unfollow")
    await db.commit()

    response = client.get("/audience", params={"state": "all", "mutual": "yes"})

    assert [row["did"] for row in response.context["rows"]] == [current]
