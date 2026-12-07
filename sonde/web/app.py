"""FastAPI application."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI, Form, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from sonde.api.auth import authenticator
from sonde.config import settings
from sonde.jobs import registry

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

# Referenced by the follow-back handler since M23 and never defined, so every
# failed write raised NameError *inside its own except block*: the operator got
# a 500 and `record_follow_failure` never ran, which made "a failed write is
# logged, not swallowed" untrue for the whole of that time. Invisible to the
# tests because they exercised the store function directly and never the route.
log = logging.getLogger("sonde.web")
access_log = logging.getLogger("sonde.access")
# Polled by Docker's probe and the nav strip: logged only when they fail.
QUIET_PATHS = ("/healthz", "/api/status")


def _step_label(key: str) -> str:
    """A job key rendered as the label people read.

    The batch summaries on /settings printed raw keys, so "groups" survived the
    rename to Circles in the one place nobody thinks to look.
    """
    from sonde.joblist import BY_KEY

    job = BY_KEY.get(key)
    return job.label.lower() if job else key


TEMPLATES.env.filters["step_label"] = _step_label

from sonde.web import headers as _headers  # noqa: E402

TEMPLATES.env.globals["static_url"] = _headers.static_url


def _as_int(value: str | int | None) -> int | None:
    """Coerce a query-string value, treating blank and junk as absent.

    HTML forms submit empty fields as "", which strict int parsing rejects with
    a 422 — taking the whole page down rather than the one filter.
    """
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _safe_path(candidate: str | None, fallback: str) -> str:
    """The one gate every caller-supplied redirect target passes through.

    Only ever a path inside sonde. Both sources — the `referer` header and a
    `back` query parameter — are attacker-controllable and go straight into a
    Location header, so this is a trust boundary rather than a convenience.

    Stripping the scheme and host is not sufficient on its own, which is how
    this was wrong from M23 until M25. A scheme-relative "//evil.example/phish"
    contains no "://" at all, so a check for that alone passes it through
    untouched — and a browser resolves a scheme-relative Location off-site.
    Anything that does not end up as a single-slash-rooted path is therefore
    discarded in favour of the caller's own fallback: backslashes because
    browsers normalise them to slashes, and "javascript:" and friends because
    they are not paths at all.

    It is one function because it was two rules. `dismiss_notice` had its own
    `back.startswith("/")` check and fell to exactly the scheme-relative bypass
    the paragraph above was written to describe. A second validator is a second
    place to get it wrong, so there is now one.
    """
    back = candidate or fallback
    if "://" in back:
        rest = back.split("://", 1)[1]
        if "/" not in rest:
            # A bare host carries no path, so there is nowhere in sonde it
            # names. Returning "/" would be safe but wrong: the caller's
            # fallback is the page it actually wanted you back on.
            return fallback
        back = "/" + rest.split("/", 1)[1]
    if not back.startswith("/") or back[:2] in ("//", "/\\"):
        return fallback
    return back


def _safe_back(request: Request, fallback: str) -> str:
    """Where to send the operator after a write, from the referer."""
    return _safe_path(request.headers.get("referer"), fallback)

STARTED_AT = time.time()


def _attention_scatter(points: list[dict]) -> dict:
    """The M17 region picked out: real reach, few follows."""
    from sonde import attention, charts

    for p in points:
        p["notable"] = attention.raw(p.get("followers"), p.get("follows")) > 0.25
    plot = charts.scatter(points, charts.Box(height=260),
                          x_key="follows", y_key="followers")
    # Direct labels, but only where they can be read. The first version took
    # the top six by reach and drew "mattbors", "wiswell" and
    # "tylerfromtheinte" on top of each other. A label that overlaps another
    # label is worse than no label, so a candidate is skipped when it lands
    # within 14px vertically of one already placed.
    notable = sorted((p for p in plot["points"] if p.get("notable")),
                     key=lambda p: -(p.get("followers") or 0))
    placed: list[dict] = []
    for point in notable:
        if any(abs(point["cy"] - other["cy"]) < 14
               and abs(point["cx"] - other["cx"]) < 150 for other in placed):
            continue
        placed.append(point)
        if len(placed) == 5:
            break
    plot["highlights"] = placed
    return plot


def _interaction_panels(series: dict) -> dict:
    """One panel per kind, each with its own scale — never stacked."""
    from sonde import charts

    panels = []
    for index, (kind, values) in enumerate(series["series"].items()):
        panels.append({
            "kind": kind, "colour": charts.SERIES[index % len(charts.SERIES)],
            "spark": charts.sparkline(values),
        })
    return {"panels": panels, "months": series["months"]}


def _composition_bars(data: dict) -> dict:
    """Store keys to interface names, at the boundary between them.

    The store says groups because its tables do; the interface says circles.
    Mapping here is what keeps that rename from reaching three tables — and
    forgetting to map is how the composition chart and the profile chips both
    silently vanished when the rename landed.
    """
    from sonde import charts

    data["circles"] = data.pop("groups")
    data["people_in_a_circle"] = data.pop("people_in_a_group")
    data["bars"] = charts.bars([(g["name"], g["n"]) for g in data["circles"]])
    return data


def create_app() -> FastAPI:
    # `openapi_url=None` as well as the two doc UIs. Without it, /openapi.json
    # serves a complete machine-readable map of every write route — harmless
    # behind Authelia, a directory of the write surface on any router that is
    # not. The API router is exactly such a router, so this stopped being
    # theoretical the moment it was added. API.md is the hand-written contract
    # and is the thing kept correct.
    app = FastAPI(title="sonde", docs_url=None, redoc_url=None, openapi_url=None)

    from sonde.web import (
        api, apikey, arrival_evidence, audience, audience_composition, audience_history,
        bot_analytics, connections, follow_suggestions, follow_ups, important_followers,
        post_responses, prototypes, reputation, setup,
    )

    app.include_router(setup.create_router(TEMPLATES))
    app.include_router(connections.create_router(TEMPLATES))
    app.include_router(api.router)
    app.include_router(arrival_evidence.create_router(TEMPLATES))
    app.include_router(audience.create_router(TEMPLATES))
    app.include_router(audience_composition.create_router(TEMPLATES))
    app.include_router(audience_history.create_router(TEMPLATES))
    app.include_router(bot_analytics.create_router(TEMPLATES))
    app.include_router(follow_suggestions.create_router(TEMPLATES))
    app.include_router(follow_ups.create_router(TEMPLATES))
    app.include_router(important_followers.create_router(TEMPLATES))
    app.include_router(post_responses.create_router(TEMPLATES))
    app.include_router(prototypes.create_router(TEMPLATES))
    app.include_router(reputation.create_router(TEMPLATES))

    @app.on_event("startup")
    async def _begin_setup() -> None:
        await setup.startup(app)

    @app.on_event("shutdown")
    async def _stop_setup() -> None:
        await setup.shutdown(app)

    @app.exception_handler(api.ApiError)
    async def _api_error(request: Request, exc: api.ApiError):
        """One error shape for the whole API.

        FastAPI's own `{"detail": ...}` would be a second shape, appearing
        exactly when a client is least equipped to parse it, so nothing under
        the prefix raises HTTPException.
        """
        return api.error_response(exc.status, exc.code, exc.message)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        """Keep the API to one error shape, including the ones it never raises.

        A mistyped path under the prefix is answered by the router, not by a
        route, so it never reaches `ApiError` and used to come back as
        FastAPI's `{"detail": "Not Found"}`. Two error shapes on one API means
        every client needs two parsers, and discovers the second one in
        production.
        """
        if api.apikey.guards(request.url.path):
            code = "not_found" if exc.status_code == 404 else "error"
            return api.error_response(exc.status_code, code,
                                      str(exc.detail))
        return await http_exception_handler(request, exc)

    @app.middleware("http")
    async def api_calls_must_carry_a_token(request: Request, call_next):
        """The only thing standing in front of `/api/v1`.

        The API's Traefik router carries no Authelia — a machine client cannot
        do an interactive 2FA login — so unlike every other route here, this
        one is reachable from the internet by anybody. The check is on the path
        prefix rather than on a list of routes so that a route added under it
        later is guarded before it is written, and it runs in front of the
        router so an unauthenticated caller cannot map the API by watching
        which paths 404.
        """
        if not apikey.guards(request.url.path):
            return await call_next(request)

        if not apikey.configured():
            # No tokens issued means the operator never asked for a machine
            # surface. Saying so beats 401ing a correct token forever.
            return api.error_response(
                503, "api_disabled",
                "The sonde API is not configured. Set a Sonde API token.")

        client = apikey.identify(request.headers)
        if client is None:
            log.warning("refused an unauthenticated API call to %s",
                        request.url.path)
            return api.error_response(
                401, "unauthenticated",
                "Send Authorization: Bearer <token>.")

        scope = apikey.needed_scope(request.method, request.url.path)
        if not client.may(scope):
            log.warning("API client %r lacks the %s scope for %s %s",
                        client.name, scope, request.method, request.url.path)
            return api.error_response(
                403, "forbidden",
                f"This token does not have the {scope!r} scope.")

        request.state.api_client = client
        response = await call_next(request)
        # Personal data crossing a proxy. Nothing here is worth a shared cache
        # holding on to, and an intermediary that did would be serving one
        # client's answers to another.
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.middleware("http")
    async def writes_must_come_from_sonde(request: Request, call_next):
        """The one gate in front of every state-changing request.

        A middleware rather than a dependency on each write, because the
        failure mode of a per-route check is forgetting it on the route added
        next month — and the routes that most need it are the ones that write
        to Bluesky. See `sonde/web/origin.py` for why `same-site` is refused.
        """
        from sonde.web import origin

        reason = origin.refusal(request.method, request.headers)
        if reason is not None:
            log.warning("refused a write to %s from elsewhere (%s)",
                        request.url.path, reason)
            if apikey.guards(request.url.path):
                # Same refusal, in the shape the API promises for every error.
                # This one is only reachable from a browser page, which is not
                # the API's client — but "errors are always this object" has to
                # be true without exceptions or it is not worth documenting.
                return api.error_response(
                    403, "forbidden",
                    "This write did not come from sonde, so it was refused.")
            return PlainTextResponse(
                "This write did not come from sonde, so it was refused.",
                status_code=403,
            )
        blocked = setup.gate(request)
        return blocked if blocked is not None else await call_next(request)

    # Added after the two guards, so it runs outside them and logs their
    # 401s and 403s too. Replaces uvicorn's access log, which carried the
    # query string: LOG-2 keeps query strings out of every log, so the path
    # only, and never the API client's token (it is in a header).
    @app.middleware("http")
    async def access_line(request: Request, call_next):
        start = time.monotonic()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        except asyncio.CancelledError:
            status = 499   # the client went away: nginx's code, not a 500
            raise
        finally:
            path = request.url.path
            if status >= 400 or not (path in QUIET_PATHS or path.startswith("/static/")):
                ms = round((time.monotonic() - start) * 1000)
                access_log.log(
                    logging.ERROR if status >= 500 else logging.INFO,
                    "%s %s %d %dms", request.method, path, status, ms,
                    extra={"method": request.method, "path": path, "status": status, "ms": ms},
                )

    # Added last, so it is outermost: the guards' 401s and 403s carry the
    # policy too. Every response gets it, JSON and CSS included; a policy is
    # only consulted where it applies, and "every response" is easier to keep
    # true than a list of the ones that matter (sonde/web/headers.py).
    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.update(_headers.HEADERS)
        # Pages list thousands of people by name: no shared cache may keep
        # one (BUG-21). `private`, not `no-store`, so the browser's own
        # back/forward cache still works. The API sets its own.
        if (request.url.path in setup.CLAIM_PATHS | setup.IMPORT_PATHS
                or request.url.path == connections.PATH
                or request.url.path.startswith(connections.PATH + "/")):
            response.headers["Cache-Control"] = "no-store"
        elif response.headers.get("content-type", "").startswith("text/html"):
            response.headers.setdefault("Cache-Control", "private")
        return response

    # app.css and sonde.js. Behind Authelia like every page, on the main
    # router; the access log already skips /static/ (access_line).
    app.mount("/static", StaticFiles(directory=_headers.STATIC_DIR), name="static")

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        """Unauthenticated liveness probe.

        This is the one surface Authelia does not guard, so it exposes only
        liveness and staleness — never follower data. It needs its own Traefik
        router (see compose.yml); Authelia attaches to the router, not the path.
        """
        from sonde.db import store

        payload = {
            "status": "ok",
            "uptime_seconds": round(time.time() - STARTED_AT, 1),
            "build": settings.build_sha,
        }
        # Job kinds and ages only — never follower data. This is the one
        # surface Authelia does not guard.
        payload["jobs_running"] = registry.running()
        payload["scheduler"] = bool(
            getattr(app.state, "scheduler", None)
            and app.state.scheduler.running
        )
        if not settings.actor or setup.import_pending(app):
            payload["last_sync"] = None
            payload["last_sync_age_seconds"] = None
            return JSONResponse(payload)
        try:
            payload["last_sync"] = await store.last_sync_summary()
            payload["last_sync_age_seconds"] = await store.last_sync_age_seconds()
        except Exception:
            # A missing or unopened DB must not make the container look dead.
            payload["last_sync"] = None
            payload["last_sync_age_seconds"] = None
        return JSONResponse(payload)

    @app.get("/api/status")
    async def api_status(request: Request) -> JSONResponse:
        """Live job state for the nav strip. Polled; keep it cheap."""
        from sonde.db import store

        scheduler = getattr(request.app.state, "scheduler", None)
        upcoming = []
        if scheduler is not None:
            for job in scheduler.get_jobs():
                if job.next_run_time:
                    upcoming.append({
                        "id": job.id,
                        "next_run": job.next_run_time.isoformat(),
                        "in_seconds": max(
                            round((job.next_run_time - datetime.now(timezone.utc))
                                  .total_seconds()), 0,
                        ),
                    })
            upcoming.sort(key=lambda j: j["in_seconds"])

        initial_import = await store.initial_follower_import_status()
        running = registry.snapshot()
        if initial_import != "complete" and any(job["kind"] == "full" for job in running):
            initial_import = "running"
        return JSONResponse({
            "running": running,
            "scheduled": upcoming,
            "scheduler": scheduler is not None and scheduler.running,
            "last_sync_age_seconds": await store.last_sync_age_seconds(),
            "initial_import": initial_import,
        })

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request) -> HTMLResponse:
        from sonde.db import audience_composition, important_followers, reputation, store

        from sonde import charts

        baseline_ready = await store.follower_baseline_ready()
        stats = await store.dashboard_stats()
        personal = None
        if baseline_ready or not stats["empty"]:
            personal = {
                "important": await important_followers.important_followers_summary(),
                "reputation": await reputation.reputation_summary(),
                "composition": await audience_composition.summary(),
            }
        # Arrivals, not account-creation cohorts: the homepage answers "what
        # happened lately". The full creation history lives on /followers, where
        # there is room for six years of it.
        arrivals = await store.weekly_arrivals()
        return TEMPLATES.TemplateResponse(
            request=request, name="index.html",
            context={
                "stats": stats, "settings": settings,
                "baseline_ready": baseline_ready,
                "personal": personal,
                "arrivals": arrivals,
                # Operational faults belong on the page you land on, not buried
                # on /settings where nobody was looking when the backup broke.
                "notices_list": await store.active_notices(
                    kinds=("backup_failing",)),
                "arrivals_plot": charts.columns(
                    [(r["label"], r["n"]) for r in arrivals],
                    charts.Box(height=140)),
            },
        )

    @app.get("/followers/{did:path}", response_class=HTMLResponse)
    async def follower_detail(request: Request, did: str) -> HTMLResponse:
        from fastapi import HTTPException
        from sonde.db import store

        person = await store.follower_detail(did)
        if person is None:
            raise HTTPException(status_code=404, detail="not tracked")
        person["posts"] = await store.posts_for(did)
        person["moderation_lists"] = await store.lists_matching(did)
        person["affiliations"] = await store.affiliations_for(did)
        person["circles"] = await store.groups_for(did)
        person["shared"] = await store.shared_connections(did)
        person["interactions"] = await store.interactions_for(did)
        person["breakdown"] = await store.interaction_breakdown(did)
        return TEMPLATES.TemplateResponse(
            request=request, name="detail.html",
            context={"p": person, "settings": settings,
                      "all_tags": await store.group_names()},
        )

    @app.get("/export.csv")
    async def export_csv() -> StreamingResponse:
        import csv
        import io

        from sonde.db import store

        rows = await store.export_rows()
        buffer = io.StringIO()
        fields = [
            "did", "handle", "display_name", "followers_count", "follows_count",
            "posts_count", "verified_status", "trusted_verifier_status",
            "influence_score", "account_created_at",
            # `following_since` is the answer to "since when"; `first_seen_at`
            # is kept beside it because the two differ for backfilled rows and
            # an export that silently conflated them would be wrong forever.
            "following_since", "following_since_exact", "first_seen_at", "list_rank",
            "is_mutual", "is_private",
            # Semicolon-joined slugs, sorted, so the column diffs cleanly.
            "tags",
        ]
        writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        buffer.seek(0)
        return StreamingResponse(
            iter([buffer.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="sonde-followers.csv"'},
        )

    @app.get("/relationships", response_class=HTMLResponse)
    async def relationships(
        request: Request, order: str = "relationship", direction: str = "desc",
        page: str | None = None,
    ) -> HTMLResponse:
        from sonde.db import store

        per_page = 100
        page_num = max(_as_int(page) or 1, 1)
        order = order if order in store.REL_SORTABLE else "relationship"
        direction = "asc" if direction == "asc" else "desc"
        return TEMPLATES.TemplateResponse(
            request=request, name="relationships.html",
            context={
                "scatter": _attention_scatter(await store.attention_points()),
                "rows": await store.ranked_relationships(
                    limit=per_page, offset=(page_num - 1) * per_page,
                    order=order, direction=direction),
                "order": order, "direction": direction, "page": page_num,
                "settings": settings,
            },
        )

    @app.get("/interactions", response_class=HTMLResponse)
    async def interactions_page(
        request: Request, kind: str = "reply", direction: str = "inbound",
        days: int | None = None, order: str = "count",
        sort: str = "desc",
    ) -> HTMLResponse:
        """One kind at a time. A like and a reply do not belong in one ranking."""
        from sonde.db import store

        order = order if order in store.IX_SORTABLE else "count"
        sort = "asc" if sort == "asc" else "desc"
        return TEMPLATES.TemplateResponse(
            request=request, name="interactions.html",
            context={
                "rows": await store.interaction_leaderboard(
                    kind, direction=direction, days=days,
                    order=order, sort_direction=sort),
                "totals": await store.interaction_totals(days=days),
                "panels": _interaction_panels(
                    await store.interaction_series(direction=direction)),
                "window": await store.interaction_window(),
                "kinds": store.INTERACTION_KINDS,
                "kind": kind, "direction": direction, "days": days,
                "order": order, "sort": sort,
                "settings": settings,
            },
        )

    @app.get("/institutions", response_class=HTMLResponse)
    async def institutions(
        request: Request, name: str | None = None, kind: str | None = None,
        order: str = "members", direction: str = "desc",
    ) -> HTMLResponse:
        from sonde.db import store

        order = order if order in store.ORG_SORTABLE else "members"
        direction = "asc" if direction == "asc" else "desc"
        return TEMPLATES.TemplateResponse(
            request=request, name="institutions.html",
            context={
                "orgs": await store.organisation_summary(
                    order=order, direction=direction, kind=kind),
                "kinds": await store.organisation_kinds(),
                "detail": await store.organisation_members(name) if name else None,
                "name": name, "kind": kind, "order": order, "direction": direction,
                "settings": settings,
            },
        )

    @app.post("/institutions/{name}/weight")
    async def set_org_weight(name: str, weight: float = 0.7) -> RedirectResponse:
        import math
        from urllib.parse import urlencode

        from sonde.db import store

        # BUG-18: FastAPI parses "nan" and "inf" as floats.
        if not math.isfinite(weight):
            raise StarletteHTTPException(400, "weight must be a finite number")
        await store.set_organisation_weight(name, weight)
        # BUG-17: encoded, or a name with & = # breaks out of its parameter.
        return RedirectResponse(f"/institutions?{urlencode({'name': name})}",
                                status_code=303)

    # Circles were called Groups until 2026-07-29. These keep every bookmark,
    # and every link in a digest email already sent, working. 308 rather than
    # 302 so browsers and crawlers learn the new address, and because it
    # preserves the method — a POST to an old path still posts.
    @app.api_route("/groups", methods=["GET", "POST"], include_in_schema=False)
    @app.api_route("/groups/{rest:path}", methods=["GET", "POST"],
                   include_in_schema=False)
    async def circles_moved(request: Request, rest: str = "") -> RedirectResponse:
        query = f"?{request.url.query}" if request.url.query else ""
        suffix = f"/{rest}" if rest else ""
        return RedirectResponse(f"/circles{suffix}{query}", status_code=308)

    @app.get("/build")
    async def build_status() -> JSONResponse:
        """What is deployed, and whether the branch has moved past it.

        Behind Authelia like everything except /healthz. It reports commit
        subjects from a private repository, which is not something to hang off
        the one unguarded route.
        """
        from sonde.external import version

        return JSONResponse(await version.build_status())

    @app.get("/circles", response_class=HTMLResponse)
    async def groups_index(
        request: Request, slug: str | None = None,
        order: str = "influence", direction: str = "desc",
        notice: str | None = None, state: str = "all", page: str = "1",
        overlap_order: str = "containment", overlap_direction: str = "desc",
    ) -> HTMLResponse:
        from sonde.db import store
        from sonde.web.audience import positive_int

        overlap_order = overlap_order if overlap_order in store.OVERLAP_SORTABLE else "containment"
        overlap_direction = "asc" if overlap_direction == "asc" else "desc"
        order = order if order in store.MEMBER_SORTABLE else "influence"
        direction = "asc" if direction == "asc" else "desc"
        state = state if state in store.MEMBER_FILTERS else "all"
        per_page = 40
        total = await store.group_member_count(slug, state) if slug else 0
        pages = max(1, (total + per_page - 1) // per_page)
        current_page = min(positive_int(page) or 1, pages)
        return TEMPLATES.TemplateResponse(
            request=request, name="groups.html",
            context={
                "composition": _composition_bars(await store.composition()),
                "summary": await store.group_summary(),
                "slug": slug, "order": order, "direction": direction,
                "state": state, "page": current_page, "pages": pages,
                "members": await store.group_members(
                    slug, per_page, order=order, direction=direction, state=state,
                    offset=(current_page - 1) * per_page) if slug else [],
                "settings": settings,
                "notice": notice,
                "all_tags": await store.group_names(),
                "archived": await store.archived_groups(),
                "overlaps": await store.group_overlaps(order=overlap_order, direction=overlap_direction),
                "overlap_order": overlap_order, "overlap_direction": overlap_direction,
            },
        )

    @app.get("/circles/discover", response_class=HTMLResponse)
    async def discover(request: Request, status: str = "pending", order: str = "updated",
                       direction: str = "desc", page: str = "1", notice: str = "") -> HTMLResponse:
        from sonde.db import store
        from sonde.web.audience import positive_int

        status = status if status in store.CANDIDATE_STATUS else "pending"
        order = order if order in store.CANDIDATE_QUEUE_SORT else "updated"
        direction = "asc" if direction == "asc" else "desc"
        candidates, current_page, pages = await store.group_candidate_page(
            status, order, direction, positive_int(page) or 1,
        )
        return TEMPLATES.TemplateResponse(
            request=request, name="discover.html",
            context={
                "candidates": candidates, "statuses": store.CANDIDATE_STATUS,
                "status": status, "order": order, "direction": direction,
                "page": current_page, "pages": pages, "notice": notice, "settings": settings,
            },
        )

    @app.post("/circles/discover/refresh")
    async def refresh_circles() -> RedirectResponse:
        from sonde.db import store

        try:
            await registry.run("discover", store.discover_group_candidates)
            await registry.run("latent", store.discover_latent_groups)
        except Exception:
            log.exception("Circle discovery refresh failed")
            return RedirectResponse("/circles/discover?notice=refresh-failed", status_code=303)
        return RedirectResponse("/circles/discover?notice=refreshed", status_code=303)

    def review_queue(request: Request, candidate: dict | None = None) -> dict:
        from sonde.db import store
        from sonde.web.audience import positive_int

        params = request.query_params
        order = params.get("queue_order", "updated")
        status = params.get("queue_status")
        if status is None and candidate:
            if candidate["decided"] is not None:
                status = "accepted" if candidate["decided"] else "rejected"
            elif candidate["retired_at"]:
                status = "older"
        return {
            "queue_status": status if status in store.CANDIDATE_STATUS else "pending",
            "queue_order": order if order in store.CANDIDATE_QUEUE_SORT else "updated",
            "queue_direction": "asc" if params.get("queue_direction") == "asc" else "desc",
            "queue_page": positive_int(params.get("queue_page")) or 1,
        }

    @app.get("/circles/discover/{candidate_id}", response_class=HTMLResponse)
    async def preview_candidate(request: Request, candidate_id: int,
                                order: str = "influence",
                                direction: str = "desc",
                                notice: str | None = None) -> HTMLResponse:
        """Who a candidate would contain, before deciding.

        Read-only by construction: the rule-based kinds are recomputed here and
        nothing is written until the operator accepts.
        """
        from fastapi import HTTPException
        from sonde.db import store

        order = order if order in store.CANDIDATE_SORTABLE else "influence"
        direction = "asc" if direction == "asc" else "desc"
        preview = await store.candidate_members(
            candidate_id, order=order, direction=direction)
        if preview is None:
            raise HTTPException(status_code=404, detail="no such candidate")
        return TEMPLATES.TemplateResponse(
            request=request, name="discover_detail.html",
            context={**preview, "settings": settings, "notice": notice, "queue": review_queue(request, preview["candidate"])},
        )

    @app.post("/circles/discover/{candidate_id}")
    async def decide(request: Request, candidate_id: int,
                     accept: bool = False,
                     did: list[str] = Form([]),
                     subset: str = Form(""), name: str = Form(""),
                     revision: str = Form(""), snapshot: str = Form(""),
                     continue_review: bool = Form(False), sort_only: bool = Form(False),
                     member_order: str = Form("")):
        """Accept or reject. `subset` marks a decision made on the preview page.

        Without that marker an empty `did` list is simply the list page's
        one-click accept, which means "take everything". With it, an empty list
        means the operator ticked nothing — a misclick, not a request for an
        empty group — so it goes back rather than creating one.
        """
        from fastapi import HTTPException
        from sonde.db import store

        queue = review_queue(request)
        if sort_only:
            key, _, way = member_order.partition("-")
            preview = await store.candidate_members(candidate_id,
                order=key if key in store.CANDIDATE_SORTABLE else "influence",
                direction="asc" if way == "asc" else "desc")
            if preview is None:
                raise HTTPException(status_code=404, detail="no such candidate")
            candidate = preview["candidate"]
            changed = snapshot != preview["snapshot"] or revision != (candidate["last_seen_at"] or candidate["first_seen_at"])
            return TEMPLATES.TemplateResponse(
                request=request, name="discover_detail.html", status_code=409 if changed else 200,
                context={**preview, "settings": settings, "queue": queue, "name": name,
                         "selected": set(did), "notice": "members-changed" if changed else None},
            )
        if accept and subset and not did:
            return RedirectResponse(f"/circles/discover/{candidate_id}?{urlencode(queue)}&notice=nobody", status_code=303)
        try:
            slug = await store.decide_candidate(candidate_id, accept, dids=did if subset else None,
                                                name=name, revision=revision, snapshot=snapshot, require_preview=True)
        except store.CandidateDecisionError as error:
            preview = await store.candidate_members(candidate_id)
            if preview is None:
                raise HTTPException(status_code=404, detail="no such candidate")
            selected = set(did)
            if accept and not subset and str(error) == "name-in-use":
                selected = {member["did"] for member in preview["members"]}
            return TEMPLATES.TemplateResponse(
                request=request, name="discover_detail.html", status_code=409,
                context={**preview, "settings": settings, "notice": str(error),
                         "name": name, "selected": selected, "queue": queue},
            )
        if continue_review:
            receipt = {"notice": "circle-created", "created": slug} if slug else {"notice": "candidate-rejected"}
            following = await store.next_pending_candidate(candidate_id, queue["queue_order"], queue["queue_direction"])
            if following:
                next_id, queue["queue_page"] = following
                params = {**queue, "queue_status": "pending", **receipt}
                return RedirectResponse(f"/circles/discover/{next_id}?{urlencode(params)}", status_code=303)
            params = {"order": queue["queue_order"], "direction": queue["queue_direction"], **receipt}
            return RedirectResponse(f"/circles/discover?{urlencode(params)}", status_code=303)
        return RedirectResponse(
            f"/circles?slug={slug}" if slug else "/circles/discover", status_code=303
        )

    @app.post("/circles/{slug}/{did}/review")
    async def review_group(request: Request, slug: str, did: str, keep: bool = True,
                           decision: str = Form(""), observed_at: str = Form("")) -> RedirectResponse:
        from sonde.db import store

        if decision not in {"", "keep", "dismiss"}:
            return RedirectResponse(f"/circles?slug={slug}&notice=membership-changed#members", status_code=303)
        updated = await store.review_group_member(slug, did, decision == "keep" if decision else keep,
                                                  observed_at=observed_at)
        back = _safe_back(request, f"/circles?slug={slug}")
        if not updated:
            back += ("&" if "?" in back else "?") + "notice=membership-changed"
        return RedirectResponse(f"{back}#members", status_code=303)

    async def _apply_tags(back: str, dids: list[str], tag: str,
                          action: str, anchor: str = "tagged") -> RedirectResponse:
        """Shared by the batch bar and the toggle chips on a detail page.

        `anchor` is what the redirect lands on. It matters more than it looks:
        the fragment used to be `#tagged-N`, which matches no element, so every
        toggle bounced you to the top of a long profile and you scrolled back
        down past the bio, the score breakdown and the events table to reach the
        chips again. Pointing it at the block you clicked in is the whole
        no-JavaScript half of making this not tedious.
        """
        from sonde.db import store

        tag = (tag or "").strip()
        if not tag or not dids:
            return RedirectResponse(f"{back}#{anchor}", status_code=303)

        if action == "add":
            # Type-to-create: an unknown name in the box makes the tag. Only on
            # add — a typo while removing must not conjure an empty tag.
            result = await store.create_group(tag)
            if result["status"] in ("invalid", "archived"):
                return RedirectResponse(f"{back}#{anchor}", status_code=303)
            slug = result["slug"]
        else:
            slug = store.slugify(tag)

        changed = await store.tag_actors(slug, dids, add=(action == "add"))
        return RedirectResponse(f"{back}#{anchor}", status_code=303)

    @app.post("/circles/new")
    async def new_group(name: str = Form("")) -> RedirectResponse:
        from sonde.db import store

        result = await store.create_group(name)
        if result["status"] == "created":
            return RedirectResponse(f"/circles?slug={result['slug']}", status_code=303)
        suffix = f"&slug={result['slug']}" if result["slug"] else ""
        return RedirectResponse(f"/circles?notice={result['status']}{suffix}",
                                status_code=303)

    @app.post("/circles/{slug}/rename")
    async def rename_group(slug: str, name: str = Form("")) -> RedirectResponse:
        from sonde.db import store

        await store.rename_group(slug, name)
        return RedirectResponse(f"/circles?slug={slug}", status_code=303)

    @app.post("/circles/{slug}/merge")
    async def merge_group(slug: str, into: str = Form("")) -> RedirectResponse:
        """Fold this group into another. The source is archived, not deleted."""
        from sonde.db import store

        result = await store.merge_groups(slug, (into or "").strip())
        if result["status"] != "merged":
            return RedirectResponse(
                f"/circles?slug={slug}&notice={result['status']}", status_code=303)
        # Both numbers, because "0 moved" alone reads as a failure when it
        # actually means the group was wholly redundant — which is the most
        # common reason to merge and happened on the first real one.
        return RedirectResponse(
            f"/circles?slug={result['target']}"
            f"&notice=merged-{result['moved']}-{result['considered']}",
            status_code=303)

    @app.post("/circles/{slug}/archive")
    async def archive_group(slug: str, undo: bool = False) -> RedirectResponse:
        from sonde.db import store

        updated = await store.archive_group(slug, archived=not undo)
        return RedirectResponse(f"/circles?slug={slug}" if undo and updated else "/circles",
                                status_code=303)

    @app.post("/circles/apply")
    async def apply_tags(request: Request, did: list[str] = Form([]),
                         tag: str = Form(""),
                         action: str = Form("add")) -> RedirectResponse:
        return await _apply_tags(_safe_back(request, "/followers"), did, tag, action)

    @app.post("/followers/{did}/tags")
    async def tag_one(request: Request, did: str, tag: str = Form(""),
                      action: str = Form("add"),
                      anchor: str = Form("circles")) -> RedirectResponse:
        """Tag one person, from wherever they were tagged.

        `anchor` is where to land afterwards: the chip grid on a profile, the
        member table on /circles. Without it every write returned you to the top
        of whichever page you were reading.
        """
        # Anchors go into a Location header, so they are not free text.
        if anchor not in ("circles", "members"):
            anchor = "circles"
        return await _apply_tags(
            _safe_back(request, f"/followers/{did}"), [did], tag, action,
            anchor=anchor)

    @app.get("/ignored", response_class=HTMLResponse)
    async def ignored(request: Request) -> HTMLResponse:
        from sonde.db import store

        return TEMPLATES.TemplateResponse(
            request=request, name="ignored.html",
            context={
                "rows": await store.ignored_followers(),
                "lists": await store.moderation_lists(),
                "dismissals": await store.dismissal_log(),
                "settings": settings,
            },
        )

    @app.post("/followers/{did}/posts")
    async def fetch_posts_now(did: str) -> RedirectResponse:
        """On-demand fetch for anyone outside the automatic set."""
        from sonde.api.client import BlueskyClient
        from sonde.sync.posts import fetch_one

        client = BlueskyClient()
        try:
            await fetch_one(client, did)
        finally:
            await client.aclose()
        return RedirectResponse(f"/followers/{did}", status_code=303)

    @app.post("/followers/{did}/known")
    async def fetch_known_now(did: str) -> RedirectResponse:
        """Read named shared connections for one person, on demand.

        The affinity index answers this for free but only from a sample of the
        accounts you follow, so it can say "at least these". This asks Bluesky
        directly — one to three calls, and it needs the app password, which is
        why it is a button rather than something that happens on page load.
        """
        from sonde.api.auth import authenticator
        from sonde.api.client import BlueskyClient
        from sonde.sync.relevance import refresh_known_followers

        if not await authenticator.token():
            return RedirectResponse(f"/followers/{did}#shared", status_code=303)

        client = BlueskyClient()
        try:
            await refresh_known_followers(client, did)
        finally:
            await client.aclose()
        return RedirectResponse(f"/followers/{did}#shared", status_code=303)

    @app.post("/followers/{did}/follow")
    async def follow_back(request: Request, did: str,
                          undo: bool = False) -> RedirectResponse:
        """One click, and one click to undo. The only write sonde makes.

        Returns the operator to the page they clicked from, because this is
        meant to be used while working down a list.
        """
        from sonde.api.client import BlueskyClient
        from sonde.api.follows import create_follow, delete_follow
        from sonde.db import store

        back = _safe_back(request, f"/followers/{did}")

        if not settings.enable_follow_write:
            return RedirectResponse(f"{back}#writes-disabled", status_code=303)

        target = await store.follow_back_target(did)
        if target is None:
            return RedirectResponse(f"{back}#unknown", status_code=303)

        if not undo:
            if target["already"]:
                return RedirectResponse(back, status_code=303)
            if not target["is_current"] or target["ignored_at"]:
                # Follow-back only: sonde never follows a stranger, so a stray
                # DID fails here rather than writing.
                return RedirectResponse(f"{back}#not-a-follower",
                                        status_code=303)

        # Stage one: the write to Bluesky, and nothing else.
        #
        # Bookkeeping used to sit inside this try, which meant a store error
        # AFTER a successful createRecord was reported as a follow that never
        # happened — while a real, public follow existed on the operator's
        # account and its URI, the only handle on undoing it, was discarded.
        # The two are different failure domains and are no longer merged.
        client = BlueskyClient()
        uri: str | None = None
        try:
            if undo:
                await delete_follow(client, target.get("follow_uri") or "")
            else:
                uri = await create_follow(client, did)
        except Exception as exc:  # noqa: BLE001 — nothing was written
            log.warning("follow-back failed for %s: %s", did, exc)
            await store.record_follow_failure(did, str(exc), undo=undo)
            return RedirectResponse(f"{back}#follow-failed", status_code=303)
        finally:
            await client.aclose()

        # Stage two: the record now exists, or is gone, and that cannot be
        # taken back. Anything failing from here is a bookkeeping problem and
        # must be reported as one.
        try:
            if undo:
                await store.forget_my_follow(did)
            else:
                await store.record_my_follow(did, uri)
        except Exception as exc:  # noqa: BLE001
            # Last resort, and deliberately ERROR with the URI in it: the
            # follow is real and sonde has just failed to write down how to
            # undo it, so the log is the only surviving copy.
            log.error(
                "WROTE TO BLUESKY BUT COULD NOT RECORD IT — "
                "did=%s undo=%s uri=%s: %s", did, undo, uri, exc)
            return RedirectResponse(f"{back}#not-recorded", status_code=303)

        return RedirectResponse(back, status_code=303)

    @app.post("/followers/{did}/ignore")
    async def ignore_follower(did: str, restore: bool = False) -> RedirectResponse:
        """Hide or restore. Always locks the decision so a moderation refresh
        cannot overrule a human."""
        from sonde.db import store

        await store.set_ignored(did, not restore, reason="manual", lock=True)
        return RedirectResponse(
            "/ignored" if restore else f"/followers/{did}", status_code=303
        )

    @app.post("/settings/lists/{rkey}")
    async def toggle_list(rkey: str, enabled: bool = False) -> RedirectResponse:
        from sonde.db import store
        from sonde.sync import moderation  # noqa: F401 - keeps the module importable

        for entry in await store.moderation_lists():
            if entry["uri"].rsplit("/", 1)[-1] == rkey:
                await store.set_list_enabled(entry["uri"], enabled)
                await store.apply_moderation_hides()
                break
        return RedirectResponse("/ignored", status_code=303)

    @app.get("/more", response_class=HTMLResponse)
    async def more_destinations(request: Request) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(
            request=request, name="more.html", context={"settings": settings},
        )

    @app.get("/patterns", response_class=HTMLResponse)
    async def interface_patterns(request: Request) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(
            request=request, name="patterns.html", context={"settings": settings},
        )

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request) -> HTMLResponse:
        from sonde.db import store
        from sonde import joblist
        from sonde.scoring import WEIGHTS
        from sonde.sync import backup

        return TEMPLATES.TemplateResponse(
            request=request, name="settings.html",
            context={
                "weights": WEIGHTS,
                "counts": await store.counts(),
                "progress": await store.hydration_progress(),
                "runs": await store.recent_runs(15),
                "active": sorted(await store.active_score_components()),
                "last_backup": await backup.last_backup(),
                "backup_attempts": await store.backup_attempts(),
                "auth": authenticator.status(),
                "lists": await store.moderation_lists(),
                "dismissals": await store.dismissal_log(),
                "needs_review": await store.get_meta("needs_review_count"),
                "running": registry.running(),
                "jobs": joblist.JOBS, "batches": joblist.BATCHES,
                "in_a_batch": joblist.IN_A_BATCH,
                "settings": settings,
            },
        )

    def _job_map() -> dict:
        """Every runnable job. Imports are local to keep app import cheap."""
        override = globals().get("_JOB_MAP_OVERRIDE")
        if override is not None:
            return override()

        from sonde.db import store
        from sonde.external import wikidata, wikipedia
        from sonde.notify import alerts, digest
        from sonde.sync import (
            affinity, backup, interactions, moderation, mutuals, posts,
            profiles, relevance, runner,
        )

        async def external_job() -> dict:
            return {"wikidata": await wikidata.refresh(),
                    "pageviews": await wikipedia.refresh()}

        return {
            "head": runner.head_sweep,
            "full": runner.full_sweep,
            "hydrate": lambda: profiles.hydrate(limit=1000),
            "follows": mutuals.sync_follows,
            "posts": posts.fetch_posts,
            "external": external_job,
            "affiliations": store.rebuild_affiliations,
            "relevance": relevance.enrich,
            "groups": store.classify_groups,
            "discover": store.discover_group_candidates,
            "latent": store.discover_latent_groups,
            "propagate": store.propagate_groups,
            "affinity": affinity.build_index,
            "interactions": interactions.sync,
            "rescore-relationships": store.score_relationships,
            "moderation": moderation.sync_lists,
            "rescore": profiles.rescore,
            "backup": backup.snapshot,
            "digest": lambda: digest.run_digest(force=True),
            # No force here: forcing an alert would mean re-sending one already
            # sent, which is the one thing the claim table exists to prevent.
            "alerts": alerts.run_alerts,
        }

    @app.post("/settings/sync/{kind}")
    async def trigger_sync(kind: str) -> RedirectResponse:
        """Manual trigger. Single-flight: a second request attaches to the run."""
        from fastapi import HTTPException

        jobs = _job_map()
        if kind not in jobs:
            raise HTTPException(status_code=404, detail="unknown job")
        # spawn() keeps a strong reference; bare create_task lets the event
        # loop drop the task mid-flight and swallow its exception.
        registry.spawn(kind, jobs[kind])
        return RedirectResponse("/settings", status_code=303)

    @app.post("/settings/batch/{key}")
    async def trigger_batch(key: str) -> RedirectResponse:
        """Run a batch's steps in order, stopping at the first failure.

        The ordering is real — enrichment needs hydrated profiles, grouping
        needs enrichment — and it used to live only in release notes.
        """
        from fastapi import HTTPException

        from sonde.joblist import BATCH_BY_KEY

        batch = BATCH_BY_KEY.get(key)
        if batch is None:
            raise HTTPException(status_code=404, detail="unknown batch")
        jobs = _job_map()

        async def run_steps() -> dict:
            results: dict = {}
            for position, step in enumerate(batch.steps, 1):
                registry.progress(key, position, len(batch.steps), "steps", step)
                results[step] = await jobs[step]()
                if isinstance(results[step], dict) and \
                        results[step].get("status") == "failed":
                    return {"status": "failed", "stopped_at": step, **results}
            return {"status": "ok", **results}

        registry.spawn(key, run_steps)
        return RedirectResponse("/settings", status_code=303)

    @app.post("/settings/accept-departures")
    async def accept_departures() -> RedirectResponse:
        """Operator override for a halted sweep — see PLAN.md integrity rule 5."""
        from sonde.sync import runner

        await runner.accept_pending_departures()
        return RedirectResponse("/settings", status_code=303)

    @app.get("/changes", response_class=HTMLResponse)
    async def changes(request: Request, event: str | None = None) -> HTMLResponse:
        from sonde.db import store

        return TEMPLATES.TemplateResponse(
            request=request,
            name="changes.html",
            context={
                "events": await store.recent_changes(200, event=event),
                "totals": await store.change_totals(),
                "growth": await store.growth_series(90),
                "event": event,
                "settings": settings,
            },
        )

    @app.get("/influential", response_class=HTMLResponse)
    async def influential(
        request: Request, page: str | None = None, order: str = "influence"
    ) -> HTMLResponse:
        from sonde.db import store
        from sonde.scoring import WEIGHTS

        per_page = 50
        page = max(_as_int(page) or 1, 1)
        rows = await store.ranked_followers(
            limit=per_page, offset=(page - 1) * per_page, order=order
        )
        return TEMPLATES.TemplateResponse(
            request=request,
            name="influential.html",
            context={
                "rows": rows, "page": page, "order": order,
                "weights": WEIGHTS, "progress": await store.hydration_progress(),
                "settings": settings,
            },
        )

    @app.get("/followers", response_class=HTMLResponse)
    async def followers(
        request: Request, page: str | None = None, order: str = "influence",
        direction: str = "desc", q: str | None = None,
        verified: bool = False, mutual: bool = False,
        min_followers: str | None = None, tag: str | None = None,
    ) -> HTMLResponse:
        """Numeric filters arrive as strings on purpose.

        An HTML form submits every field it contains, so leaving "Min
        followers" blank sends `min_followers=`. Typed as `int | None` that is
        a 422 and the page never renders — which is why sorting appeared
        broken: the form never returned a table at all.
        """
        from sonde.db import store

        per_page = 100
        page_num = max(_as_int(page) or 1, 1)
        floor = _as_int(min_followers)
        order = order if order in store.SORTABLE else "influence"
        direction = "asc" if direction == "asc" else "desc"

        from sonde import charts

        rows = await store.ranked_followers(
            limit=per_page, offset=(page_num - 1) * per_page, order=order,
            direction=direction, verified_only=verified, mutual_only=mutual,
            min_followers=floor, query=q, tag=tag,
        )
        # Moved off the homepage, which only wants the last few weeks. Six years
        # of monthly cohorts needs a page you have chosen to look at.
        cohorts = await store.account_cohorts()
        # Every link on the page has to carry the current filters, or
        # paginating or re-sorting silently drops them.
        filters = {"q": q or "", "verified": verified, "mutual": mutual,
                   "min_followers": floor if floor is not None else "",
                   "tag": tag or ""}
        return TEMPLATES.TemplateResponse(
            request=request,
            name="followers.html",
            context={
                "rows": rows, "page": page_num, "order": order,
                "direction": direction, "filters": filters,
                "q": q or "", "verified": verified, "mutual": mutual,
                "min_followers": floor, "tag": tag or "",
                "counts": await store.counts(), "settings": settings,
                "all_tags": await store.group_names(),
                "cohorts": cohorts,
                "cohort_plot": charts.columns(
                    [(r["month"], r["n"]) for r in cohorts],
                    charts.Box(height=180)),
            },
        )

    @app.get("/verified", response_class=HTMLResponse)
    async def verified(request: Request) -> HTMLResponse:
        from sonde.db import store

        summary = await store.verified_summary()
        return TEMPLATES.TemplateResponse(
            request=request,
            name="verified.html",
            context={
                "reach": await store.verification_reach(),
                "v": summary,
                # `notices` is the macro's name in the template, so the data
                # cannot also be called that.
                "notices_list": await store.active_notices(
                    kinds=("invalid_verification",)),
                "settings": settings,
            },
        )

    @app.post("/notices/{kind}/{signature}/dismiss")
    async def dismiss_notice(kind: str, signature: str,
                             back: str = "/verified"):
        """`back` is caller-supplied, so it goes through the same gate as every
        other redirect target.

        It used to be checked with `back.startswith("/")` alone, which passes a
        scheme-relative `//evil.example/phish` — the precise bypass `_safe_back`
        was written to close, in a route that never called it.
        """
        from sonde.db import store

        await store.dismiss_notice(kind, signature)
        return RedirectResponse(_safe_path(back, "/verified"), status_code=303)

    @app.post("/notices/{dismissal_id}/restore")
    async def restore_notice(dismissal_id: int) -> RedirectResponse:
        from sonde.db import store

        await store.restore_notice(dismissal_id)
        return RedirectResponse("/settings", status_code=303)

    return app


app = create_app()
