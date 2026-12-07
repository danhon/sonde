"""Browse and save private audience segments."""

from dataclasses import asdict
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from sonde.config import settings
from sonde.db import audience, store


def positive_int(value) -> int | None:
    if not isinstance(value, str) or len(value) > 19:
        return None
    try:
        number = int(value)
    except ValueError:
        return None
    return number if 0 < number <= 2**63 - 1 else None


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    @router.get("/audience", response_class=HTMLResponse)
    async def explorer(request: Request):
        params = request.query_params
        all_segments = await audience.segments()
        selected = None
        if "saved" in params:
            segment_id = positive_int(params.get("saved"))
            selected = next((item for item in all_segments if item["id"] == segment_id), None)
            if selected is None:
                raise HTTPException(404, "This segment could not be found.")
        saved_filters = asdict(selected["filters"]) if selected else {}
        if selected and not any(key in params for key in saved_filters.keys() - {"order", "direction"}):
            filters = audience.Filters.parse({**saved_filters, **params})
        else:
            filters = audience.Filters.parse(params)

        page = min(positive_int(params.get("page")) or 1, 1_000_000)
        rows, counts = await audience.matching(filters, page)
        pages = max(1, (counts["total"] + audience.PAGE_SIZE - 1) // audience.PAGE_SIZE)
        form_filters = asdict(filters)
        paging = dict(form_filters)
        if selected:
            paging["saved"] = selected["id"]
        if page > pages:
            return RedirectResponse("/audience?" + urlencode({**paging, "page": pages}), 303)
        circles = await store.group_names()
        return templates.TemplateResponse(request=request, name="audience.html", context={
            "settings": settings, "segments": all_segments, "selected": selected,
            "changed": selected is not None and selected["filters"] != filters,
            "filters": form_filters, "rows": rows, "counts": counts, "total": counts["total"],
            "circles": circles, "page": page, "pages": pages, "sort_base": paging,
            "circle_unavailable": bool(filters.circle and not any(
                circle["slug"] == filters.circle for circle in circles)),
            "previous_url": "/audience?" + urlencode({**paging, "page": page - 1}),
            "next_url": "/audience?" + urlencode({**paging, "page": page + 1}),
        })

    @router.post("/audience/save")
    async def save_segment(request: Request):
        form = await request.form()
        name = form.get("name")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 64:
            raise HTTPException(400, "Enter a segment name between 1 and 64 characters.")
        segment_id = positive_int(form.get("saved"))
        revision = positive_int(form.get("revision"))
        if "saved" in form and (not segment_id or not revision):
            raise HTTPException(400, "Choose a valid segment to update.")
        result = await audience.save(name.strip(), audience.Filters.parse(form), segment_id,
                                     revision or 0)
        if result is None:
            raise HTTPException(409, "The name is in use or the segment has changed. Reload and try again.")
        return RedirectResponse(f"/audience?saved={result}", 303)

    @router.post("/audience/delete")
    async def delete_segment(request: Request):
        form = await request.form()
        segment_id = positive_int(form.get("saved"))
        revision = positive_int(form.get("revision"))
        if not segment_id or not revision:
            raise HTTPException(400, "Choose a valid segment to delete.")
        if not await audience.delete(segment_id, revision):
            raise HTTPException(409, "The segment has changed. Reload and try again.")
        return RedirectResponse("/audience", 303)

    return router
