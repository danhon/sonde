"""Bot account enrollment and the Pacific reporting calendar."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import json
import os
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
DID = re.compile(r"did:[a-z0-9]+:[A-Za-z0-9._:%-]+")
PASSWORD_ENV = re.compile(r"SONDE_BOT_[A-Z0-9_]+_APP_PASSWORD")


@dataclass(frozen=True)
class BotAccount:
    did: str
    label: str
    password_env: str
    pds: str = "https://bsky.social"

    @property
    def password(self) -> str | None:
        return os.environ.get(self.password_env) or None


def _pds_url(value: object) -> str | None:
    if not isinstance(value, str) or any(c.isspace() for c in value):
        return None
    try:
        url = urlsplit(value)
        if (url.scheme == "https" and url.hostname and not url.username
                and not url.password and not url.query and not url.fragment
                and url.path in ("", "/")):
            return value.rstrip("/")
    except ValueError:
        return None
    return None


def configured_accounts() -> tuple[list[BotAccount], list[str]]:
    """Read the roster and return safe, operator-facing errors for bad entries."""
    raw = os.environ.get("SONDE_BOT_ACCOUNTS", "").strip()
    if not raw:
        return [], []
    try:
        entries = json.loads(raw)
    except ValueError:
        return [], ["SONDE_BOT_ACCOUNTS must contain a JSON array."]
    if not isinstance(entries, list):
        return [], ["SONDE_BOT_ACCOUNTS must contain a JSON array."]

    result = []
    issues = []
    dids = set()
    passwords = set()
    for index, entry in enumerate(entries, start=1):
        if isinstance(entry, dict):
            did = entry.get("did")
            label = entry.get("label")
            password_env = entry.get("password_env")
            pds = _pds_url(entry.get("pds", "https://bsky.social"))
            if (isinstance(did, str) and DID.fullmatch(did) and did not in dids
                    and isinstance(label, str) and 0 < len(label.strip()) <= 80
                    and isinstance(password_env, str) and PASSWORD_ENV.fullmatch(password_env)
                    and password_env not in passwords and pds):
                result.append(BotAccount(did, label.strip(), password_env, pds))
                dids.add(did)
                passwords.add(password_env)
                continue
        issues.append(f"Invalid bot account entry {index} in SONDE_BOT_ACCOUNTS.")
    return result, issues


def day_bounds(day: date) -> tuple[datetime, datetime]:
    """Half-open UTC interval for one Pacific calendar day."""
    start = datetime.combine(day, time.min, tzinfo=PACIFIC)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=PACIFIC)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


def covers(rows: list[dict], stream: str, start: datetime, end: datetime) -> bool:
    return any(row["stream"] == stream and datetime.fromisoformat(row["starts_at"]) <= start
               and datetime.fromisoformat(row["ends_at"]) >= end for row in rows)
