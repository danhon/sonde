"""The operator's important followers, recent arrivals and circles."""

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from sonde.config import settings
from sonde.db import important_followers


PAGE_SIZE = 30
ARRIVAL_DAYS = 30
VIEWS = {
    "standing": "Public standing",
    "arrivals": "Recent arrivals",
    "circles": "In your circles",
}


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    @router.get("/important-followers", response_class=HTMLResponse)
    async def important_followers_page(
        request: Request, view: str = "standing", circle: str | None = None,
        page: int = Query(1, ge=1),
    ) -> HTMLResponse:
        if view not in VIEWS:
            view = "standing"
        offset = (page - 1) * PAGE_SIZE
        groups = []
        if view == "arrivals":
            end = datetime.now(timezone.utc)
            arrivals = await important_followers.important_arrivals(end - timedelta(days=ARRIVAL_DAYS), end)
            result = {"total": len(arrivals), "rows": arrivals[offset:offset + PAGE_SIZE]}
        elif view == "circles":
            members, groups = await important_followers.in_your_circles(circle or None)
            result = {"total": len(members), "rows": members[offset:offset + PAGE_SIZE]}
        else:
            result = await important_followers.important_followers_summary(PAGE_SIZE, offset=offset)
        return templates.TemplateResponse(
            request=request, name="important_followers.html",
            context={**result, "settings": settings, "view": view, "views": VIEWS, "groups": groups,
                     "circle": circle, "page": page, "offset": offset, "arrival_days": ARRIVAL_DAYS,
                     "page_size": PAGE_SIZE},
        )

    return router
