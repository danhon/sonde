"""M7.5 — showing what the app is doing.

Every test here is a regression for something found in production on
2026-07-27, when the report was "there is no progress indicator so I can't tell
if it's working properly or if it's running anything in the background."
"""

import asyncio
import re

import pytest
from fastapi.testclient import TestClient

from sonde.db import store
from sonde.jobs import JobRegistry, registry
from sonde import scheduler
from sonde.web.app import create_app
from tests.fakes import actor


@pytest.fixture(autouse=True)
async def _db(tmp_path):
    store.set_db_path(str(tmp_path / "activity.db"))
    await store.connect()
    yield
    await store.close()
    store.set_db_path(None)


@pytest.fixture
def client(tmp_path):
    store.set_db_path(str(tmp_path / "activity.db"))
    with TestClient(create_app()) as c:
        yield c


# --------------------------------------------- orphaned runs (bug 1)

async def test_a_restart_mid_job_does_not_leave_a_job_running_forever():
    """Nothing else resolves these, so they persisted indefinitely."""
    run_id = await store.start_run("full")
    assert (await store.recent_runs())[0]["status"] == "running"

    closed = await store.reconcile_orphaned_runs()

    assert closed == 1
    row = (await store.recent_runs())[0]
    assert row["status"] == "interrupted"
    assert row["ended_at"] is not None
    assert "restart" in (row["error"] or "")


async def test_interrupted_is_distinct_from_failed():
    """They did not fail. Conflating the two hides real failures."""
    await store.start_run("full")
    await store.reconcile_orphaned_runs()
    assert (await store.recent_runs())[0]["status"] == "interrupted"


async def test_reconciliation_leaves_finished_runs_alone():
    ok_id = await store.start_run("head")
    await store.finish_run(ok_id, status="ok", completed=1)
    await store.start_run("full")

    assert await store.reconcile_orphaned_runs() == 1
    statuses = {r["kind"]: r["status"] for r in await store.recent_runs()}
    assert statuses["head"] == "ok"
    assert statuses["full"] == "interrupted"


async def test_an_interrupted_run_is_not_reported_as_the_last_sync():
    """healthz must not claim a job that never finished as the last good sync."""
    good = await store.start_run("full")
    await store.finish_run(good, status="ok", completed=1, actors_seen=10_042)
    await store.start_run("hydrate")
    await store.reconcile_orphaned_runs()

    summary = await store.last_sync_summary()
    assert summary["kind"] == "full"
    assert summary["status"] == "ok"


# ------------------------------------------- partial progress (bug 5)

async def test_an_interrupted_run_records_how_far_it_reached():
    run_id = await store.start_run("full")
    await store.record_progress(run_id, pages=47, actors=4_100, calls=47)
    await store.reconcile_orphaned_runs()

    row = (await store.recent_runs())[0]
    assert row["pages_fetched"] == 47
    assert row["actors_seen"] == 4_100
    assert row["status"] == "interrupted"


async def test_record_progress_ignores_an_empty_update():
    run_id = await store.start_run("full")
    await store.record_progress(run_id)  # must not raise or wipe columns
    assert (await store.recent_runs())[0]["pages_fetched"] == 0


async def test_last_sync_age_is_reported():
    run_id = await store.start_run("full")
    await store.finish_run(run_id, status="ok", completed=1)
    age = await store.last_sync_age_seconds()
    assert age is not None and age < 5


async def test_last_sync_age_is_none_before_any_run():
    assert await store.last_sync_age_seconds() is None


# ------------------------------------------------ live progress (registry)

async def test_progress_is_reported_while_a_job_runs():
    registry = JobRegistry()
    started, release = asyncio.Event(), asyncio.Event()

    async def job() -> dict:
        registry.progress("full", 47, 115, "pages", "4,100 followers seen")
        started.set()
        await release.wait()
        return {"status": "ok"}

    task = registry.spawn("full", job)
    await started.wait()

    snapshot = registry.snapshot()
    assert len(snapshot) == 1
    assert snapshot[0]["kind"] == "full"
    assert snapshot[0]["current"] == 47
    assert snapshot[0]["total"] == 115
    assert snapshot[0]["pct"] == pytest.approx(40.9, abs=0.1)
    assert snapshot[0]["unit"] == "pages"
    assert snapshot[0]["elapsed"] >= 0

    release.set()
    await task
    assert registry.snapshot() == []


async def test_progress_on_an_untracked_kind_is_a_noop():
    JobRegistry().progress("nothing", 1, 2, "pages")  # must not raise


async def test_pct_is_none_without_a_known_total():
    registry = JobRegistry()
    started, release = asyncio.Event(), asyncio.Event()

    async def job() -> dict:
        registry.progress("rescore", 5)
        started.set()
        await release.wait()
        return {}

    task = registry.spawn("rescore", job)
    await started.wait()
    assert registry.snapshot()[0]["pct"] is None
    release.set()
    await task


async def test_spawn_keeps_a_reference_so_the_task_cannot_vanish():
    """Bare create_task lets the loop drop a task nobody awaits, exception and all."""
    registry = JobRegistry()
    done = asyncio.Event()

    async def job() -> dict:
        await asyncio.sleep(0)
        done.set()
        return {"status": "ok"}

    registry.spawn("head", job)
    del job  # only the registry's reference remains
    await asyncio.wait_for(done.wait(), timeout=2)


async def test_a_failing_background_job_does_not_crash_the_app():
    registry = JobRegistry()

    async def job() -> dict:
        raise RuntimeError("boom")

    task = registry.spawn("full", job)
    await asyncio.gather(task, return_exceptions=True)
    assert registry.running() == []


# ----------------------------------------------------- /api/status

def test_status_endpoint_reports_idle(client):
    body = client.get("/api/status").json()
    assert body["running"] == []
    assert body["scheduler"] is False
    assert "last_sync_age_seconds" in body
    assert body["scheduled"] == []
    assert body["initial_import"] == "pending"


async def test_first_import_reports_active_and_failed_instead_of_idle(client):
    started, release = asyncio.Event(), asyncio.Event()

    async def import_followers():
        run_id = await store.start_run("full")
        await store.begin_follower_baseline()
        await store.record_follower_sightings([actor("did:plc:partial")], 0, backfilled=True)
        started.set()
        await release.wait()
        await store.finish_run(run_id, status="failed", error="private diagnostic")
        head_id = await store.start_run("head")
        await store.finish_run(head_id, status="ok", completed=1)

    task = registry.spawn("full", import_followers)
    await started.wait()
    try:
        assert client.get("/api/status").json()["initial_import"] == "running"
    finally:
        release.set()
        await task

    response = client.get("/api/status")
    assert response.json()["initial_import"] == "failed"
    assert "private diagnostic" not in response.text


@pytest.mark.parametrize("baseline,expected", [("partial", "full"), ("legacy", "head"),
                                               ("empty-complete", "head")])
async def test_startup_uses_baseline_state(baseline, expected, monkeypatch):
    if baseline == "partial":
        await store.start_run("full")
        await store.begin_follower_baseline()
    if baseline != "empty-complete":
        await store.record_follower_sightings([actor("did:plc:existing")], 0, backfilled=True)
    else:
        run_id = await store.start_run("full")
        await store.finish_run(run_id, status="ok", completed=1)

    first_job = asyncio.get_running_loop().create_future()

    async def full():
        first_job.set_result("full")

    async def head():
        first_job.set_result("head")

    async def no_catch_up(_scheduler):
        return []

    monkeypatch.setattr(scheduler, "run_full", full)
    monkeypatch.setattr(scheduler, "run_head", head)
    monkeypatch.setattr(scheduler, "_catch_up", no_catch_up)
    app = create_app()
    scheduler.attach_scheduler(app)
    async with app.router.lifespan_context(app):
        assert await asyncio.wait_for(first_job, timeout=2) == expected


async def test_complete_import_with_no_followers_has_a_ready_empty_state(client):
    run_id = await store.start_run("full")
    await store.finish_run(run_id, status="ok", completed=1)

    assert client.get("/api/status").json()["initial_import"] == "complete"
    assert "No followers found" in client.get("/").text


def test_status_endpoint_leaks_no_follower_data(client):
    """It is polled constantly; keep it to job state."""
    blob = repr(client.get("/api/status").json())
    assert "did:" not in blob
    assert "bsky.social" not in blob


def page_and_script(client, path: str) -> str:
    """The page plus the script it loads.

    The strip's code moved out of base.html into static/sonde.js so the CSP
    can refuse inline script (sonde#6); a page still has to *load* it.
    """
    html = client.get(path).text
    src = re.search(r'<script src="(/static/sonde\.js[^"]*)"', html)
    assert src, f"{path} does not load sonde.js"
    return html + client.get(src.group(1)).text


def test_every_page_carries_the_activity_strip(client):
    """The complaint was not being able to tell from anywhere that it works."""
    for path in ("/", "/followers", "/influential", "/verified", "/changes", "/settings"):
        html = page_and_script(client, path)
        assert 'id="activity"' in html, path
        assert "/api/status" in html, path


def test_the_strip_handles_an_expired_session(client):
    """The poll gets an Authelia redirect, not JSON; it must say so."""
    html = page_and_script(client, "/")
    assert 'redirect: "error"' in html
    assert "Session expired" in html


def test_polling_adapts_to_whether_anything_is_running(client):
    html = page_and_script(client, "/")
    assert "BUSY = 3000" in html and "IDLE = 15000" in html


# ------------------------------------------------- status rendering

async def test_a_running_job_does_not_render_as_a_failure(client):
    """The dashboard styled status as ok-or-red, so in-flight looked like a crash."""
    await store.start_run("full")
    html = client.get("/").text
    row = html[html.index("running") - 400: html.index("running") + 20]
    assert "text-red-700" not in row
    assert "text-slate-500" in row


async def test_an_interrupted_job_does_not_render_as_a_failure(client):
    await store.start_run("full")
    await store.reconcile_orphaned_runs()
    html = client.get("/settings").text
    row = html[html.index("interrupted") - 400: html.index("interrupted") + 20]
    assert "text-red-700" not in row


async def test_a_genuine_failure_still_renders_red(client):
    run_id = await store.start_run("full")
    await store.finish_run(run_id, status="failed", error="boom")
    html = client.get("/").text
    row = html[html.index(">failed") - 400: html.index(">failed") + 20]
    assert "text-red-700" in row


# ------------------------------------- scheduler state across restarts

async def test_last_run_ages_reports_per_kind():
    """Interval timers reset on restart, so 'when did this last succeed'
    has to come from the database instead."""
    full = await store.start_run("full")
    await store.finish_run(full, status="ok", completed=1)
    hyd = await store.start_run("hydrate")
    await store.finish_run(hyd, status="ok", completed=1)

    ages = await store.last_run_ages()
    assert set(ages) == {"full", "hydrate"}
    assert all(0 <= v < 5 for v in ages.values())


async def test_last_run_ages_ignores_unsuccessful_runs():
    """An interrupted or failed run must not count as 'recently done',
    or catch-up would skip a job that never actually completed."""
    interrupted = await store.start_run("full")
    await store.reconcile_orphaned_runs()
    failed = await store.start_run("hydrate")
    await store.finish_run(failed, status="failed", error="boom")

    assert await store.last_run_ages() == {}


async def test_catch_up_runs_jobs_that_are_overdue(monkeypatch):
    """The real failure: deploy every 4h and the 6h full sweep never fires,
    so departures are never detected."""
    from sonde import scheduler as sched

    calls = []

    class FakeJob:
        def __init__(self, jid):
            self.id, self.func = jid, lambda: None

    class FakeScheduler:
        def get_job(self, jid):
            return FakeJob(jid)

        def add_job(self, func, trigger, **kw):
            calls.append(kw["id"])

    # Nothing has ever run: everything is overdue.
    overdue = await sched._catch_up(FakeScheduler())

    # Asserted against the registry rather than a hardcoded list, so adding a
    # scheduled job doesn't silently leave it out of catch-up.
    assert set(overdue) == set(sched.CATCH_UP)
    assert calls == [f"catchup-{jid}" for jid in overdue]
    assert {"full", "hydrate", "follows"} <= set(overdue)


async def test_catch_up_skips_jobs_that_ran_recently():
    from sonde import scheduler as sched  # noqa: F401

    for _, (kind, _interval) in sched.CATCH_UP.items():
        run_id = await store.start_run(kind)
        await store.finish_run(run_id, status="ok", completed=1)

    class FakeScheduler:
        def get_job(self, jid):
            raise AssertionError("should not schedule a job that just ran")

        def add_job(self, *a, **kw):
            raise AssertionError("should not schedule a job that just ran")

    assert await sched._catch_up(FakeScheduler()) == []


async def test_catch_up_staggers_so_jobs_do_not_all_fire_at_once():
    """116 + 40 + 46 calls together would queue behind the rate limiter
    and starve the head sweep."""
    from sonde import scheduler as sched

    run_dates = []

    class FakeScheduler:
        def get_job(self, jid):
            return type("J", (), {"id": jid, "func": lambda: None})()

        def add_job(self, func, trigger, **kw):
            run_dates.append(kw["run_date"])

    await sched._catch_up(FakeScheduler())

    gaps = [
        (run_dates[i + 1] - run_dates[i]).total_seconds()
        for i in range(len(run_dates) - 1)
    ]
    assert all(g >= 60 for g in gaps), f"jobs fire too close together: {gaps}"


# --------------------------------- concurrent jobs share the API budget

async def test_clicking_several_jobs_runs_them_in_parallel_not_a_queue():
    registry = JobRegistry()
    started, release = [], asyncio.Event()

    async def job(name):
        started.append(name)
        await release.wait()
        return {}

    registry.spawn("full", lambda: job("full"))
    registry.spawn("posts", lambda: job("posts"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert set(started) == {"full", "posts"}, "both start; there is no queue"
    assert set(registry.running()) == {"full", "posts"}
    release.set()


async def test_every_client_shares_one_rate_limiter():
    """Clients used to build their own, so the configured cap multiplied by the
    number of concurrent jobs — measured at 18 req/s against a configured 3, on
    an IP shared with two other apps."""
    from sonde.api.client import BlueskyClient, reset_shared_limiter

    reset_shared_limiter()
    a, b = BlueskyClient("https://fake"), BlueskyClient("https://fake")
    try:
        assert a.limiter is b.limiter
    finally:
        await a.aclose()
        await b.aclose()
        reset_shared_limiter()


async def test_an_explicit_rate_still_gets_a_private_limiter():
    """Tests need to run flat out without touching the shared budget."""
    from sonde.api.client import BlueskyClient, reset_shared_limiter, shared_limiter

    reset_shared_limiter()
    fast = BlueskyClient("https://fake", per_second=1000)
    try:
        assert fast.limiter is not shared_limiter()
        assert fast.limiter.rate == 1000
    finally:
        await fast.aclose()
        reset_shared_limiter()


def test_the_strip_names_every_running_job(client):
    html = page_and_script(client, "/")
    assert "Running ${plural(jobs.length" in html or "plural(jobs.length" in html
