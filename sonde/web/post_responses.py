"""Operator pages for captured responses grouped by post."""

from __future__ import annotations

from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from sonde.config import settings
from sonde.db import post_responses

_DAYS = {"7": "Last 7 days", "30": "Last 30 days", "90": "Last 90 days",
         "all": "All captured responses"}
_ORDER = {"people": "Distinct people", "total": "Total responses",
          "replies": "Replies", "latest": "Latest response"}
_PAGE_SIZE = 25
_Page = Annotated[int, Query(ge=1, le=(2**63 - 1) // _PAGE_SIZE)]


def _filters(days: str, order: str) -> tuple[str, str]:
    return (days if days in _DAYS else "30",
            order if order in _ORDER else "people")


def _days(days: str) -> int | None:
    return None if days == "all" else int(days)


def _post_url(did: str, rkey: str) -> str:
    return f"https://bsky.app/profile/{quote(did, safe=':')}/post/{quote(rkey, safe=':')}"


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    @router.get("/post-responses", response_class=HTMLResponse)
    async def post_response_index(
        request: Request, days: str = "30", order: str = "people", page: _Page = 1,
    ) -> HTMLResponse:
        days, order = _filters(days, order)
        did = await post_responses.operator_did()
        posts = []
        if did is not None:
            posts = await post_responses.ranked(
                did, days=_days(days), order=order, limit=_PAGE_SIZE + 1,
                offset=(page - 1) * _PAGE_SIZE,
            )
            for post in posts:
                post["url"] = _post_url(did, post["rkey"])
        return templates.TemplateResponse(
            request=request, name="post_responses.html",
            context={
                "settings": settings, "known_operator": did is not None,
                "posts": posts[:_PAGE_SIZE], "page": page, "list_page": page,
                "has_next": len(posts) > _PAGE_SIZE,
                "days": days, "order": order, "windows": _DAYS, "orders": _ORDER,
            },
        )

    @router.get("/post-responses/{rkey}", response_class=HTMLResponse)
    async def post_response_detail(
        request: Request, rkey: str, days: str = "30", order: str = "people",
        page: _Page = 1, list_page: _Page = 1,
    ) -> HTMLResponse:
        if not post_responses.RECORD_KEY.fullmatch(rkey) or rkey in (".", ".."):
            raise HTTPException(404, "Post not found")
        did = await post_responses.operator_did()
        if not did:
            raise HTTPException(404, "Post not found")

        days, order = _filters(days, order)
        post, responders = await post_responses.detail(
            post_responses.post_prefix(did) + rkey, days=_days(days), limit=_PAGE_SIZE,
            offset=(page - 1) * _PAGE_SIZE,
        )
        if post is None:
            raise HTTPException(404, "Post not found")
        post["rkey"] = rkey
        post["url"] = _post_url(did, rkey)
        for person in responders:
            person["profile_url"] = "https://bsky.app/profile/" + quote(person["did"], safe=":")
        return templates.TemplateResponse(
            request=request, name="post_responses.html",
            context={
                "settings": settings, "known_operator": True,
                "post": post, "responders": responders,
                "page": page, "list_page": list_page,
                "has_next": page * _PAGE_SIZE < post["people"],
                "days": days, "order": order, "windows": _DAYS,
            },
        )

    return router
