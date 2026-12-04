"""Private report for captured responses to the operator's posts."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated
from urllib.parse import quote, urlencode

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from sonde.api.client import RateLimited
from sonde.config import settings
from sonde.db import post_responses, store
from sonde.sync.notifications import POSTS_BATCH, fetch_preview_batch

_DAYS = {"7": "Last 7 days", "30": "Last 30 days", "90": "Last 90 days",
         "all": "All captured responses"}
_ORDER = {"people": "Most people", "total": "Most responses",
          "replies": "Most direct replies", "latest": "Latest response",
          "historical": "Most unconfirmed replies"}
_RESPONDER_ORDER = {"total": "Most responses", "latest": "Latest response", "profile": "Profile A–Z"}
_AUDIENCES = {"current": "Current follower", "former": "Former follower",
              "other": "Other known account", "unknown": "Profile unknown"}
_KINDS = {"likes": "Likes", "reposts": "Reposts", "replies": "Direct replies", "quotes": "Quotes"}
_PAGE_SIZE = POSTS_BATCH
_Page = Annotated[int, Query(ge=1, le=(2**63 - 1) // _PAGE_SIZE)]
_PREVIEW_TIMEOUT = 2.5


def _filters(days: str, order: str) -> tuple[str, str]:
    return (days if days in _DAYS else "30", order if order in _ORDER else "people")


def _days(days: str) -> int | None:
    return None if days == "all" else int(days)


def _post_url(did: str, rkey: str) -> str:
    return f"https://bsky.app/profile/{quote(did, safe=':')}/post/{quote(rkey, safe=':')}"


def _trend(
    now: datetime, days: int | None, daily: dict[str, int], coverage: list[tuple[datetime, datetime]],
) -> tuple[list[dict], str]:
    observed = {date.fromisoformat(day): n for day, n in daily.items()}
    if days is not None:
        start = now - timedelta(days=days)
    else:
        known_days = [*observed, *(left.date() for left, _ in coverage if left <= now)]
        if not known_days:
            return [], ""
        start = datetime.combine(min(known_days), time.min, tzinfo=timezone.utc)

    dates = (now.date() - start.date()).days + 1
    # A day for short windows, up to ~32 bins for the full history. Anchor
    # multi-day bins at the oldest shown day so every event belongs to one.
    step = 1 if dates <= 32 else 7 * ((dates + 223) // 224)
    buckets = []
    for offset in range(0, dates, step):
        first = start.date() + timedelta(days=offset)
        last = start.date() + timedelta(days=min(offset + step, dates) - 1)
        left = max(start, datetime.combine(first, time.min, tzinfo=timezone.utc))
        right = min(now, datetime.combine(last, time.max, tzinfo=timezone.utc))
        buckets.append({
            "start": first, "end": last, "total": 0,
            "covered": any(a <= left and right <= b for a, b in coverage),
        })
    for day, total in observed.items():
        buckets[(day - start.date()).days // step]["total"] += total
    peak = max(bucket["total"] for bucket in buckets)
    for bucket in buckets:
        bucket["height"] = round(100 * bucket["total"] / peak, 3) if peak else 0
    return buckets, "Daily totals" if step == 1 else f"{step}-day totals"


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()
    preview_lock = asyncio.Lock()

    async def load_previews(uris: list[str]) -> bool:
        """One rate-limited request on explicit action, with a short wait budget."""
        if not uris:
            return True
        if preview_lock.locked():
            return False
        from sonde.api.client import BlueskyClient

        async with preview_lock:
            cached = await store.post_previews(uris)
            missing = [uri for uri in uris if uri not in cached]
            if not missing:
                return True
            try:
                async with asyncio.timeout(_PREVIEW_TIMEOUT):
                    async with BlueskyClient(max_retries=0) as client:
                        fetched = await fetch_preview_batch(client, missing)
            except (TimeoutError, httpx.HTTPError, RateLimited, ValueError):
                return False
            await store.save_post_previews(fetched, only_missing=True)
            return True

    @router.post("/post-responses", response_class=RedirectResponse)
    @router.get("/post-responses", response_class=HTMLResponse)
    async def post_response_index(
        request: Request, days: str = "30", order: str = "people", page: _Page = 1,
        preview_lookup: str = "",
    ) -> Response:
        days, order = _filters(days, order)
        did = await post_responses.operator_did()
        now = datetime.now(timezone.utc)
        summary, posts, daily = None, [], {}
        if did is not None:
            summary, posts, daily = await post_responses.report(
                did, now=now, days=_days(days), order=order, limit=_PAGE_SIZE + 1,
                offset=(page - 1) * _PAGE_SIZE,
            )
            for post in posts:
                post["url"] = _post_url(did, post["rkey"])
        shown = posts[:_PAGE_SIZE]
        missing = [post["subject"] for post in shown if not post["preview_cached"]]
        if request.method == "POST":
            params = {"days": days, "order": order, "page": page}
            if not await load_previews(missing):
                params["preview_lookup"] = "failed"
            return RedirectResponse("/post-responses?" + urlencode(params), status_code=303)

        coverage = await post_responses.coverage_intervals() if did else []
        trend, trend_interval = _trend(now, _days(days), daily, coverage) if did else ([], "")
        return templates.TemplateResponse(
            request=request, name="post_responses.html",
            context={
                "settings": settings, "known_operator": did is not None, "kinds": _KINDS,
                "summary": summary, "trend": trend, "trend_interval": trend_interval,
                "posts": shown, "page": page, "page_size": _PAGE_SIZE,
                "has_next": len(posts) > _PAGE_SIZE,
                "days": days, "order": order, "windows": _DAYS, "orders": _ORDER,
                "missing_previews": len(missing), "preview_failed": preview_lookup == "failed",
            },
        )

    @router.post("/post-responses/{rkey}", response_class=RedirectResponse)
    @router.get("/post-responses/{rkey}", response_class=HTMLResponse)
    async def post_response_detail(
        request: Request, rkey: str, days: str = "30", order: str = "people",
        page: _Page = 1, list_page: _Page = 1, kind: str = "all", audience: str = "all",
        responder_order: str = "total", preview_lookup: str = "",
    ) -> Response:
        if not post_responses.RECORD_KEY.fullmatch(rkey) or rkey in (".", ".."):
            raise HTTPException(404, "Post not found")
        did = await post_responses.operator_did()
        if not did:
            raise HTTPException(404, "Post not found")

        days, order = _filters(days, order)
        audience = audience if audience in _AUDIENCES else "all"
        kind = kind if kind in _KINDS else "all"
        responder_order = responder_order if responder_order in _RESPONDER_ORDER else "total"
        uri = post_responses.post_prefix(did) + rkey
        post, responders, matched = await post_responses.detail(
            uri, now=datetime.now(timezone.utc), days=_days(days), limit=_PAGE_SIZE,
            offset=(page - 1) * _PAGE_SIZE, kind=kind, audience=audience, order=responder_order,
        )
        if post is None:
            raise HTTPException(404, "Post not found")
        if request.method == "POST":
            params = {"days": days, "order": order, "page": page, "list_page": list_page,
                      "kind": kind, "audience": audience, "responder_order": responder_order}
            if not await load_previews([] if post["preview_cached"] else [uri]):
                params["preview_lookup"] = "failed"
            return RedirectResponse(
                f"/post-responses/{quote(rkey)}?{urlencode(params)}", status_code=303,
            )

        post["rkey"] = rkey
        post["url"] = _post_url(did, rkey)
        for person in responders:
            person["profile_url"] = "https://bsky.app/profile/" + quote(person["did"], safe=":")
        return templates.TemplateResponse(
            request=request, name="post_response_detail.html",
            context={
                "settings": settings, "post": post, "responders": responders, "matched_people": matched,
                "page": page, "list_page": list_page, "page_size": _PAGE_SIZE,
                "has_next": page * _PAGE_SIZE < matched,
                "days": days, "order": order, "windows": _DAYS,
                "audience": audience, "kind": kind, "responder_order": responder_order,
                "audiences": _AUDIENCES, "kinds": _KINDS, "responder_orders": _RESPONDER_ORDER,
                "preview_failed": preview_lookup == "failed",
            },
        )

    return router
