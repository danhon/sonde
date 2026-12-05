"""The SMTP credential is read here, never through template settings."""

import os
from email.message import EmailMessage

import aiosmtplib

from sonde import installation
from sonde.config import settings


class DeliveryError(Exception):
    """An SMTP failure whose text is safe to store or log."""


async def send(message: EmailMessage) -> None:
    email = installation.browser_email()
    password = email.password if email else os.getenv("SMTP_PASSWORD", "")
    try:
        await aiosmtplib.send(
            message,
            hostname=settings.smtp_host,
            port=settings.smtp_port,
            username=settings.smtp_username,
            password=password,
            use_tls=settings.smtp_port == 465,
            start_tls=settings.smtp_port != 465,
        )
    except (aiosmtplib.SMTPException, OSError, ValueError) as exc:
        # A server response can contain the credential used in AUTH. Callers
        # log and persist delivery errors, so keep only the exception type.
        raise DeliveryError(f"SMTP delivery failed ({type(exc).__name__})") from None
