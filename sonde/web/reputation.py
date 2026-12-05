"""Private report on changes in the operator's audience and responses."""

from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from sonde.config import settings
from sonde.db.reputation import WINDOW_DAYS, reputation_report


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    @router.get("/reputation", response_class=HTMLResponse)
    async def reputation_page(
        request: Request, as_of: date | None = None,
        signal: Literal["arrivals", "responders", "likes", "replies", "shares"] | None = None,
        period: Literal["current", "previous"] = "current",
        page: Annotated[int, Query(ge=1)] = 1,
        person: Annotated[str | None, Query(max_length=512)] = None,
    ) -> HTMLResponse:
        today = datetime.now(timezone.utc).date()
        earliest = date.min + timedelta(days=2 * WINDOW_DAYS + 1)
        if as_of is not None and not earliest <= as_of <= today:
            raise HTTPException(status_code=422, detail="Choose an end date for two completed periods.")
        if person is not None and signal in {None, "arrivals"}:
            raise HTTPException(status_code=404)
        anchor = as_of or today
        report = await reputation_report(anchor, signal=signal, period=period, page=page, person=person)
        if person is not None and report["selection"]["person"] is None:
            raise HTTPException(status_code=404)

        def evidence_url(key: str, window: str, *, page: int = 1, person: str | None = None) -> str:
            query = {"as_of": anchor.isoformat(), "signal": key, "period": window}
            if person is not None:
                query["person"] = person
            if page > 1:
                query["page"] = str(page)
            return f"/reputation?{urlencode(query)}"

        return templates.TemplateResponse(
            request=request, name="reputation.html",
            context={"settings": settings, "report": report, "evidence_url": evidence_url},
            headers={"Cache-Control": "private, no-store"},
        )

    return router
