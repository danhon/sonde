"""Operator-only prototype for comparing responses around a follow arrival."""

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from sonde.config import settings
from sonde.db import arrival_evidence, post_responses, store


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    @router.get("/prototypes/arrivals", response_class=HTMLResponse)
    async def arrival_evidence_page(request: Request, days: str = "1") -> HTMLResponse:
        window = 7 if days == "7" else 1
        did = await post_responses.operator_did()
        evidence = await arrival_evidence.compare_windows(did, window) if did else None
        if evidence is not None:
            previews = await store.post_previews([post["uri"] for post in evidence["posts"]])
            for post in evidence["posts"]:
                post["preview"] = previews.get(post["uri"])
        return templates.TemplateResponse(
            request=request, name="arrival_evidence.html",
            context={"settings": settings, "days": window, "evidence": evidence},
        )

    return router
