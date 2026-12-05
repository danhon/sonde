"""Claim a fresh installation, then import its first public follower list."""

from __future__ import annotations

import asyncio
import re

import httpx
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from sonde import installation
from sonde.config import settings
from sonde.db import store
from sonde.jobs import registry

CLAIM_PATHS = frozenset({"/setup", "/setup/resolve", "/setup/confirm"})
IMPORT_PATHS = frozenset({"/setup/import", "/setup/import-status", "/setup/import/retry"})
STATIC_PATHS = frozenset({"/static/app.css", "/static/sonde.js"})
HANDLE = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", re.IGNORECASE | re.ASCII)
DID = re.compile(r"did:(?:plc|web):[A-Za-z0-9.:%_-]+")


def secure_channel(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    return request.url.hostname in {"localhost", "127.0.0.1", "::1"}


def import_pending(app: FastAPI) -> bool:
    return installation.current().account is not None and not getattr(app.state, "initial_import_complete", False)


async def startup(app: FastAPI) -> None:
    from sonde.api.auth import load_browser_credentials

    installation.clear_cache()
    await load_browser_credentials()
    app.state.initial_import_complete = False
    app.state.setup_blocked = False
    if installation.current().account:
        await store.reconcile_orphaned_runs()
        app.state.initial_import_complete = await store.follower_baseline_ready()
        if not app.state.initial_import_complete:
            queue_import(app)
    elif not settings.actor:
        app.state.setup_blocked = await store.existing_history()
        if not app.state.setup_blocked and (code := installation.issue_code()):
            # Deployment operators can read the container console. This short-
            # lived bootstrap proof never goes to the persistent app log.
            print(f"Sonde setup code (expires in {installation.CODE_MINUTES} minutes): {code}",
                  flush=True)


async def shutdown(app: FastAPI) -> None:
    task = getattr(app.state, "first_import_task", None)
    if task is not None and not task.done():
        task.cancel()
        await registry.cancel("full")
        await asyncio.gather(task, return_exceptions=True)
    if not getattr(app.state, "scheduler", None) and (installation.current().account or not settings.actor):
        await store.close()


def gate(request: Request):
    path = request.url.path
    if path == "/healthz" or path in STATIC_PATHS:
        return None
    if not settings.actor:
        available, destination = CLAIM_PATHS, "/setup"
    elif import_pending(request.app):
        available, destination = CLAIM_PATHS | IMPORT_PATHS, "/setup/import"
    else:
        return None
    if path in available:
        return None
    if path == "/" and request.method in {"GET", "HEAD"}:
        return RedirectResponse(destination, status_code=303, headers={"Cache-Control": "no-store"})
    return PlainTextResponse("Not found", status_code=404)


async def _import_followers(app: FastAPI) -> dict:
    from sonde.api.client import BlueskyClient
    from sonde.sync import runner

    async with BlueskyClient(public_only=True) as client:
        result = await runner.full_sweep(client)
    if await store.follower_baseline_ready():
        app.state.initial_import_complete = True
        start_scheduler = getattr(app.state, "start_scheduler", None)
        if start_scheduler:
            await start_scheduler()
    return result


def queue_import(app: FastAPI) -> None:
    task = getattr(app.state, "first_import_task", None)
    if task is None or task.done():
        app.state.first_import_task = registry.spawn("full", lambda: _import_followers(app))


async def _progress(app: FastAPI) -> dict:
    status = await store.initial_follower_import_status()
    task = getattr(app.state, "first_import_task", None)
    if import_pending(app) and task is not None and not task.done():
        status = "running"
    job = next((job for job in registry.snapshot() if job["kind"] == "full"), {})
    return {"status": status, "pages": job.get("current", 0), "detail": job.get("detail", "")}


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    def render(request: Request, phase: str, status: int = 200, **context):
        return templates.TemplateResponse(
            request=request, name="setup.html", status_code=status,
            context={"phase": phase, **context},
        )

    def refused(request: Request):
        if not secure_channel(request):
            return PlainTextResponse("Open Sonde on localhost or through your HTTPS sign-in.", 426)
        return None

    @router.get("/setup")
    async def setup_page(request: Request):
        if response := refused(request):
            return response
        if settings.actor:
            location = "/setup/import" if import_pending(request.app) else "/"
            return RedirectResponse(location, status_code=303)
        return render(request, "blocked" if request.app.state.setup_blocked else "claim")

    @router.post("/setup/resolve")
    async def resolve(request: Request):
        from sonde.api.client import BlueskyClient, RateLimited
        from sonde.api.graph import get_profile

        if response := refused(request):
            return response
        if settings.actor or request.app.state.setup_blocked:
            return render(request, "unavailable", 409)
        async with request.form() as form:
            code = str(form.get("code", "")).strip()
            actor = str(form.get("actor", "")).strip().removeprefix("@")
        code_hash = installation.verify_code(code) if len(code) <= 128 else None
        if code_hash is None:
            return render(request, "claim", 403, error="The setup code is incorrect or expired. Get a current code from your deployment console and try again.")
        if len(actor) > 253 or not (HANDLE.fullmatch(actor) or DID.fullmatch(actor)):
            return render(request, "claim", 400, error="Enter a Bluesky handle such as name.bsky.social, or a DID beginning with did:plc: or did:web:.")
        try:
            async with BlueskyClient() as client:
                profile = await get_profile(client, actor)
        except httpx.HTTPStatusError as error:
            if error.response.status_code in {400, 404}:
                return render(request, "claim", 404, actor=actor, error="Bluesky could not find that account. Check the handle or DID and try again.")
            return render(request, "claim", 502, actor=actor, error="Bluesky could not look up that account right now. Try again in a moment.")
        except (httpx.RequestError, RateLimited, ValueError):
            return render(request, "claim", 502, actor=actor, error="Bluesky could not look up that account right now. Try again in a moment.")
        if not isinstance(profile, dict):
            return render(request, "claim", 502, actor=actor, error="Bluesky returned an incomplete account. Check the handle or DID and try again.")
        did, handle = profile.get("did"), profile.get("handle")
        if not isinstance(did, str) or not DID.fullmatch(did) or not isinstance(handle, str) or not handle:
            return render(request, "claim", 502, actor=actor, error="Bluesky returned an incomplete account. Check the handle or DID and try again.")
        account = installation.Account(did, handle)
        return render(request, "confirm", account=account, name=profile.get("displayName"),
                      selection=installation.confirmation(account, code_hash))

    @router.post("/setup/confirm")
    async def confirm(request: Request):
        from sonde.api.auth import load_browser_credentials

        if response := refused(request):
            return response
        if settings.actor or request.app.state.setup_blocked:
            return render(request, "unavailable", 409)
        async with request.form() as form:
            selection = str(form.get("selection", ""))
        if len(selection) > 4096 or not installation.claim(selection):
            if settings.actor:
                return render(request, "unavailable", 409)
            return render(request, "claim", 403, error="This confirmation is invalid or expired. Enter a current setup code and find the account again.")
        queue_import(request.app)
        await load_browser_credentials()
        return RedirectResponse("/setup/import", status_code=303)

    @router.get("/setup/import")
    async def import_page(request: Request):
        if response := refused(request):
            return response
        account = installation.current().account
        if account is None:
            return RedirectResponse("/", status_code=303)
        return render(request, "import", account=account, progress=await _progress(request.app))

    @router.get("/setup/import-status")
    async def import_status(request: Request):
        if response := refused(request):
            return response
        if installation.current().account is None:
            return PlainTextResponse("Not found", 404)
        return JSONResponse(await _progress(request.app))

    @router.post("/setup/import/retry")
    async def retry(request: Request):
        if response := refused(request):
            return response
        if not settings.actor:
            return RedirectResponse("/setup", status_code=303)
        if import_pending(request.app):
            queue_import(request.app)
        return RedirectResponse("/setup/import", status_code=303)

    return router
