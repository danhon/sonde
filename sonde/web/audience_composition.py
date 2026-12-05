"""Private audience composition report and evidence rosters."""

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from sonde.config import settings
from sonde.db import audience_composition as composition
from sonde.web.audience import positive_int

PAGE_SIZE = 50
STATUSES = {"supported": "Counted", "former": "Former affiliations",
            "unreviewed": "Unreviewed suggestions"}


def _group_order(group: composition.Group) -> tuple[int, str]:
    return -len(group.supported), group.label.casefold()


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    @router.get("/audience-composition", response_class=HTMLResponse)
    async def overview(request: Request) -> HTMLResponse:
        report = await composition.load()
        lenses = []
        for key, label in composition.LENSES.items():
            groups = sorted(report.groups[key].values(), key=_group_order)
            lenses.append({
                "key": key, "label": label, "coverage": report.count(report.coverage(key)),
                "groups": [{"group": group, "counts": report.count(group.supported)}
                           for group in groups if group.supported],
                "suggestions": [group for group in groups if group.unreviewed],
                "former_only": [group for group in groups if group.former and not group.supported],
            })
        return templates.TemplateResponse(request=request, name="audience_composition.html", context={
            "settings": settings, "lenses": lenses, "audience": report.count(report.people),
            "cohorts": composition.COHORTS, "since": report.since,
        })

    @router.get("/audience-composition/{lens}", response_class=HTMLResponse)
    async def detail(request: Request, lens: str, group: str | None = None, cohort: str = "all",
                     status: str = "supported", page: str = "1") -> HTMLResponse:
        if lens not in (*composition.LENSES, "people") or cohort not in composition.COHORTS:
            raise HTTPException(404, "Audience composition view not found.")
        if status not in STATUSES or (status != "supported" and (not group or lens == "people")):
            raise HTTPException(404, "Audience composition evidence not found.")

        report = await composition.load()
        audience = {did: person for did, person in report.people.items()
                    if cohort == "all" or cohort == person["cohort"]}
        status_counts = {}
        if lens == "people" and group is None:
            title = composition.COHORTS[cohort]
            roster = dict.fromkeys(audience, ())
        elif group is None:
            title = f"{composition.LENSES[lens]} coverage"
            roster = report.coverage(lens)
        else:
            selected = report.group(lens, group)
            if selected is None:
                raise HTTPException(404, "Audience composition group not found.")
            title = selected.label
            status_counts = {key: len(audience.keys() & getattr(selected, key).keys()) for key in STATUSES}
            roster = {did: [(None, evidence) for evidence in sources]
                      for did, sources in getattr(selected, status).items()}
        matches = [person | {"evidence": roster[did]} for did, person in audience.items() if did in roster]
        pages = max(1, (len(matches) + PAGE_SIZE - 1) // PAGE_SIZE)
        current_page = min(positive_int(page) or 1, pages)
        offset = (current_page - 1) * PAGE_SIZE
        return templates.TemplateResponse(request=request, name="audience_composition.html", context={
            "settings": settings, "title": title, "group": group, "lens": lens,
            "cohort": cohort, "cohorts": composition.COHORTS,
            "people": matches[offset:offset + PAGE_SIZE], "total": len(matches),
            "status": status, "statuses": STATUSES, "status_counts": status_counts,
            "page": current_page, "pages": pages,
        })

    return router
