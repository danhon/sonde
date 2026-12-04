"""Operator view of people worth reviewing on Bluesky."""

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from sonde.config import settings
from sonde.db import follow_suggestions, store

PAGE_SIZE = 25
SORTS = {
    "evidence": "Best evidence",
    "shared": "Most shared connections",
    "recent": "Latest reply exchange",
}


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    @router.get("/follow-suggestions", response_class=HTMLResponse)
    async def suggestions(
        request: Request, circle: str = "", crossover: str = "", order: str = "evidence",
        page: int = Query(1, ge=1, le=(2**63 - 1) // PAGE_SIZE),
    ) -> HTMLResponse:
        if not circle:
            circle, crossover = crossover, ""
        if circle == crossover:
            crossover = ""
        order = order if order in SORTS else "evidence"
        circles = await store.group_names()
        active_slugs = {group["slug"] for group in circles}
        unavailable = any(slug and slug not in active_slugs for slug in (circle, crossover))
        data = await follow_suggestions.read_page(
            actor=settings.actor, hide_private=settings.respect_no_unauthenticated,
            circle=circle or None, crossover=crossover or None, unavailable=unavailable,
            order=order, limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE,
        )
        return templates.TemplateResponse(
            request=request, name="follow_suggestions.html", context={
                **data, "settings": settings, "circles": circles, "circle": circle,
                "crossover": crossover, "order": order, "sorts": SORTS, "page": page,
                "pages": max(1, (data["total"] + PAGE_SIZE - 1) // PAGE_SIZE),
                "unavailable": unavailable, "reply_days": follow_suggestions.REPLY_DAYS,
                "reply_bonus": follow_suggestions.REPLY_BONUS,
            },
        )

    return router
