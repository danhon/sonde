"""Prototype for comparing the named audience at two observed cutoffs."""

from datetime import date, timedelta
from typing import Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from sonde.config import settings
from sonde.db import audience_history

_PAGE_SIZE = 40


def _day(raw: str | None, fallback: date) -> date:
    if raw:
        try:
            return date.fromisoformat(raw)
        except ValueError:
            pass
    return fallback


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    @router.get("/prototypes/history", response_class=HTMLResponse)
    async def audience_history_page(
        request: Request, a: str | None = None, b: str | None = None,
        cohort: Literal["joined", "gone", "stayed"] | None = None,
        page: int = Query(1, ge=1, le=1_000_000),
        order: str = "activity", direction: str = "desc",
    ) -> HTMLResponse:
        bounds = await audience_history.bounds()
        context = {"settings": settings, "bounds": bounds}
        if bounds:
            order = order if order in audience_history.SORT_COLUMNS else "activity"
            direction = "asc" if direction == "asc" else "desc"
            first, last = map(date.fromisoformat, bounds)
            first_choice = _day(a, max(first, last - timedelta(days=30)))
            second_choice = _day(b, last)
            a_day = min(last, max(first, first_choice))
            b_day = min(last, max(first, second_choice))
            start, end = sorted((a_day, b_day))
            state = cohort or ("stayed" if start == end else "joined")
            dates = {"a": start.isoformat(), "b": end.isoformat()}
            comparison = await audience_history.compare(
                **dates, cohort=state, limit=_PAGE_SIZE, offset=(page - 1) * _PAGE_SIZE,
                order=order, direction=direction,
            )
            last_page = max(1, (comparison["counts"][state] + _PAGE_SIZE - 1) // _PAGE_SIZE)
            context.update(
                **dates, **comparison, cohort=state, page=page, last_page=last_page,
                order=order, direction=direction,
                dates_adjusted=(a is not None and a != dates["a"]) or (b is not None and b != dates["b"]),
            )
        return templates.TemplateResponse(request=request, name="audience_history.html", context=context)

    return router
