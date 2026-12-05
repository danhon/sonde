"""Operator controls for private Bluesky and SMTP configuration."""

from __future__ import annotations

import re
from email.headerregistry import Address
from email.errors import HeaderParseError
from ipaddress import ip_address

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from sonde import installation
from sonde.api.auth import authenticator, load_browser_credentials
from sonde.config import settings
from sonde.web.setup import secure_channel

PATH = "/settings/connections"
APP_PASSWORD = re.compile(r"[a-zA-Z0-9]{4}(?:-[a-zA-Z0-9]{4}){3}")
SMTP_HOST = re.compile(r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*")


def _valid_host(host: str) -> bool:
    try:
        ip_address(host)
        return True
    except ValueError:
        return 0 < len(host) <= 253 and SMTP_HOST.fullmatch(host) is not None


def _valid_address(value: str) -> bool:
    if not value or len(value) > 254:
        return False
    try:
        return bool(Address(addr_spec=value).domain)
    except (ValueError, HeaderParseError):
        return False


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter(prefix=PATH)

    def render(request: Request, status: int = 200, error: str | None = None):
        saved = installation.current()
        return templates.TemplateResponse(
            request=request, name="connections.html", status_code=status,
            context={"settings": settings, "error": error, "auth": authenticator.status(),
                     "env_app_password": bool(installation.environment_app_password()),
                     "env_email": installation.environment_email(), "browser_email": saved.email is not None},
        )

    def redirect():
        return RedirectResponse(PATH, status_code=303)

    def refused(request: Request):
        if not secure_channel(request):
            return PlainTextResponse("Open Sonde on localhost or through your HTTPS sign-in.", 426)
        return None

    @router.get("")
    async def connections_page(request: Request):
        return refused(request) or render(request)

    @router.post("/bluesky")
    async def save_bluesky(request: Request):
        if response := refused(request):
            return response
        if installation.environment_app_password():
            return render(request, 409, "Change this app password in your deployment and restart Sonde.")
        async with request.form() as form:
            password = str(form.get("password", "")).strip()
        if not APP_PASSWORD.fullmatch(password):
            return render(request, 400, "Enter the app password Bluesky generated in the form xxxx-xxxx-xxxx-xxxx.")
        installation.save_app_password(settings.actor, password)
        await load_browser_credentials(force=True)
        return redirect()

    @router.post("/bluesky/remove")
    async def remove_bluesky(request: Request):
        if response := refused(request):
            return response
        if installation.environment_app_password():
            return render(request, 409, "Remove this app password from your deployment and restart Sonde.")
        installation.save_app_password(settings.actor, None)
        await load_browser_credentials(force=True)
        return redirect()

    @router.post("/email")
    async def save_email(request: Request):
        if response := refused(request):
            return response
        if installation.environment_email():
            return render(request, 409, "Change these email settings in your deployment and restart Sonde.")
        async with request.form() as form:
            host = str(form.get("host", "")).strip()
            port_value = str(form.get("port", "")).strip()
            username = str(form.get("username", "")).strip()
            recipient = str(form.get("recipient", "")).strip()
            password = str(form.get("password", ""))
        try:
            port = int(port_value)
        except ValueError:
            port = 0
        if not _valid_host(host) or not 1 <= port <= 65535:
            return render(request, 400, "Enter a mail server hostname or IP address and a port from 1 to 65535.")
        if not (_valid_address(username) and _valid_address(recipient)):
            return render(request, 400, "Enter a sender and recipient email address.")
        if not 0 < len(password) <= 1024 or "\n" in password or "\r" in password:
            return render(request, 400, "Enter the SMTP password provided by your mail service.")
        installation.save_email(installation.Email(host, port, username, recipient, password))
        return redirect()

    @router.post("/email/remove")
    async def remove_email(request: Request):
        if response := refused(request):
            return response
        if installation.environment_email():
            return render(request, 409, "Remove these email settings from your deployment and restart Sonde.")
        installation.save_email(None)
        return redirect()

    return router
