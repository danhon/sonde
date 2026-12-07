"""Operator review pages for Sonde's exploratory features."""

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from sonde import charts
from sonde.config import settings
from sonde.db import prototypes


def gap_plot(days: list[dict]) -> dict | None:
    changes = [abs(day["gap_step"]) for day in days if day["gap_step"] is not None]
    if not changes:
        return None
    box = charts.Box(height=160)
    midline = box.top + box.inner_height / 2
    slot = box.inner_width / len(days)
    peak = max(changes) or 1
    bars = []
    for index, day in enumerate(days):
        value = day["gap_step"]
        if value is None:
            continue
        height = charts.linear(abs(value), 0, peak, box.inner_height / 2 - 4)
        bars.append({
            "day": day["day"], "value": value, "x": box.left + index * slot,
            "y": midline - height if value >= 0 else midline,
            "height": height, "width": max(1, slot - 2),
        })
    return {"box": box, "midline": midline, "bars": bars,
            "first": days[0]["day"], "last": days[-1]["day"]}


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    @router.get("/prototypes", response_class=HTMLResponse)
    async def review(request: Request):
        return templates.TemplateResponse(request=request, name="prototypes.html", context={
            "settings": settings,
        })

    @router.get("/prototypes/measurement", response_class=HTMLResponse)
    async def measurement(request: Request, window: str = "30", order: str = "signals"):
        window = window if window in ("14", "30", "90") else "30"
        order = order if order in ("signals", "date", "departures") else "signals"
        audit = await prototypes.measurement_audit(int(window))
        days = list(reversed(audit["days"]))
        if order == "signals":
            days.sort(key=lambda day: (bool(day["failed"] or day["interrupted"] or day["held"] or day["overridden"]),
                                       abs(day["gap_step"] or 0)), reverse=True)
        elif order == "departures":
            days.sort(key=lambda day: (day["lost"] is not None, day["lost"] or 0), reverse=True)
        return templates.TemplateResponse(request=request, name="measurement_audit.html", context={
            "settings": settings, "audit": audit, "days": days, "window": window,
            "order": order, "plot": gap_plot(audit["days"]),
        })

    @router.get("/prototypes/crossovers", response_class=HTMLResponse)
    async def crossovers(request: Request, left: str = "", right: str = ""):
        data = await prototypes.circle_crossovers(left[:48], right[:48])
        return templates.TemplateResponse(request=request, name="circle_crossovers.html", context={
            "settings": settings, **data,
        })

    return router
