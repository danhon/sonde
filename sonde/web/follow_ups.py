"""Operator follow-ups, with local actions against the evidence shown."""

import re
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from sonde.config import settings
from sonde.db import follow_ups

_POST_URI = re.compile(
    r"at://(did:[a-z0-9]+:[A-Za-z0-9._:-]+|[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)"
    r"/app\.bsky\.feed\.post/([A-Za-z0-9._~:-]{1,512})"
)
_MAX_SQLITE_ID = 2**63 - 1
_PAGE_SIZE = 30
PageNumber = Annotated[int | None, Query(ge=1)]


def _post_link(uri: str | None) -> str | None:
    match = _POST_URI.fullmatch(uri or "")
    if match and match[2] not in {".", ".."}:
        return f"https://bsky.app/profile/{match[1]}/post/{match[2]}"
    return None


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter(prefix="/follow-ups")

    @router.get("", response_class=HTMLResponse)
    async def follow_ups_page(
        request: Request, reply_page: PageNumber = None, reconnect_page: PageNumber = None,
        deferred_page: PageNumber = None,
    ) -> HTMLResponse:
        queues = await follow_ups.queues()
        pages = {"reply_page": reply_page, "reconnect_page": reconnect_page, "deferred_page": deferred_page}
        sections = {}
        for kind, rows in queues.items():
            page_key = f"{kind}_page"
            last_page = max(1, (len(rows) + _PAGE_SIZE - 1) // _PAGE_SIZE)
            page = min(pages[page_key] or 1, last_page)
            if pages[page_key] is not None:
                pages[page_key] = page
            start = (page - 1) * _PAGE_SIZE
            selected = rows[start:start + _PAGE_SIZE]
            sections[kind] = {
                "rows": selected, "count": len(rows), "page": page,
                "last_page": last_page, "page_key": page_key,
            }
            for row in selected:
                row["post_url"] = _post_link(row["post_uri"])
                row["thread_url"] = _post_link(row["thread"])
        return templates.TemplateResponse(
            request=request, name="follow_ups.html", context={
                "sections": sections,
                "base": pages,
                "recent_days": follow_ups.RECENT_DAYS,
                "history_days": follow_ups.HISTORY_DAYS,
                "snooze_days": follow_ups.SNOOZE_DAYS,
                "settings": settings,
            },
        )

    @router.post("/state")
    async def change_follow_up(
        kind: follow_ups.Kind = Form(...),
        evidence_id: int = Form(..., ge=1, le=_MAX_SQLITE_ID),
        revision: int = Form(..., ge=0, le=_MAX_SQLITE_ID),
        action: follow_ups.Action = Form(...),
        reply_page: PageNumber = None,
        reconnect_page: PageNumber = None,
        deferred_page: PageNumber = None,
    ) -> RedirectResponse:
        await follow_ups.set_state(kind, evidence_id, revision, action)
        pages = {"reply_page": reply_page, "reconnect_page": reconnect_page, "deferred_page": deferred_page}
        query = urlencode({key: page for key, page in pages.items() if page is not None})
        suffix = f"?{query}" if query else ""
        return RedirectResponse(f"/follow-ups{suffix}#{kind}", status_code=303)

    return router
