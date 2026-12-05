"""Private, volume-local setup state, separate from the report database."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path

CODE_MINUTES = 30


@dataclass(frozen=True)
class Account:
    did: str
    handle: str


@dataclass(frozen=True)
class Email:
    host: str
    port: int
    username: str
    recipient: str
    password: str = field(repr=False)


@dataclass(frozen=True)
class Installation:
    account: Account | None = None
    app_password: str | None = field(default=None, repr=False)
    password_actor: str | None = None
    email: Email | None = field(default=None, repr=False)


def environment_actor() -> str:
    return os.getenv("BLUESKY_ACTOR", "").strip()


def _path() -> Path:
    from sonde.db import store

    return Path(f"{store.data_path()}.installation.sqlite3")


@contextmanager
def _write():
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("PRAGMA secure_delete = ON")
        conn.execute("""CREATE TABLE IF NOT EXISTS installation (
          id INTEGER PRIMARY KEY CHECK (id = 1), did TEXT, handle TEXT,
          code_hash BLOB, expires_at REAL, app_password TEXT, password_actor TEXT, email TEXT
        )""")
        conn.execute("INSERT OR IGNORE INTO installation (id) VALUES (1)")
        yield conn
    clear_cache()


@lru_cache(maxsize=1)
def _read(path: Path) -> Installation:
    if not path.exists():
        return Installation()
    # The owner console may create the file while the app is starting. Writers
    # initialize the table before taking any action with the bootstrap code.
    with closing(sqlite3.connect(path)) as conn:
        exists = conn.execute("SELECT 1 FROM sqlite_schema WHERE name = 'installation'").fetchone()
        if exists is None:
            return Installation()
        row = conn.execute("""SELECT did, handle, app_password, password_actor, email
                              FROM installation WHERE id = 1""").fetchone()
    if row is None:
        return Installation()
    did, handle, app_password, password_actor, email = row
    return Installation(Account(did, handle) if did else None, app_password, password_actor,
                        Email(**json.loads(email)) if email else None)


def current() -> Installation:
    return _read(_path())


def clear_cache() -> None:
    _read.cache_clear()


def issue_code() -> str | None:
    """Replace the unclaimed installation's code. Called only from the host console."""
    if environment_actor():
        return None
    code = secrets.token_urlsafe(24)
    with _write() as conn:
        cursor = conn.execute("""
            UPDATE installation SET code_hash = ?, expires_at = ? WHERE id = 1 AND did IS NULL
        """, (_digest(code), time.time() + CODE_MINUTES * 60))
    return code if cursor.rowcount else None


def _digest(code: str) -> bytes:
    return hashlib.sha256(code.encode()).digest()


def _active_hash() -> bytes | None:
    path = _path()
    if not path.exists():
        return None
    with closing(sqlite3.connect(path)) as conn:
        row = conn.execute("""SELECT code_hash FROM installation
            WHERE id = 1 AND did IS NULL AND expires_at > ?""", (time.time(),)).fetchone()
    return row[0] if row else None


def verify_code(code: str) -> bytes | None:
    current_hash = _active_hash()
    if current_hash is not None and hmac.compare_digest(current_hash, _digest(code)):
        return current_hash
    return None


def confirmation(account: Account, code_hash: bytes) -> str:
    """Bind the confirmed account to proof without sending the code to the page."""
    payload = base64.urlsafe_b64encode(json.dumps(asdict(account)).encode())
    signature = hmac.digest(code_hash, payload, "sha256").hex()
    return f"{payload.decode()}.{signature}"


def claim(selection: str) -> bool:
    """Consume both the code and its selections atomically on a successful claim."""
    code_hash = _active_hash()
    if not code_hash or environment_actor():
        return False
    try:
        payload, signature = selection.encode("ascii").split(b".", maxsplit=1)
        expected = hmac.digest(code_hash, payload, "sha256").hex().encode()
        if not hmac.compare_digest(expected, signature):
            return False
        account = Account(**json.loads(base64.urlsafe_b64decode(payload)))
    except (ValueError, TypeError, binascii.Error):
        return False
    with _write() as conn:
        cursor = conn.execute("""UPDATE installation
            SET did = ?, handle = ?, code_hash = NULL, expires_at = NULL
            WHERE id = 1 AND did IS NULL AND code_hash = ? AND expires_at > ?
        """, (account.did, account.handle, code_hash, time.time()))
    return cursor.rowcount == 1


def environment_app_password() -> str | None:
    actor = environment_actor()
    account = current().account
    if not actor or (account and actor != account.did and actor.lower() != account.handle.lower()):
        return None
    return os.getenv("BLUESKY_APP_PASSWORD") or None


def environment_email() -> bool:
    return any(os.getenv(key) for key in ("SMTP_HOST", "SMTP_USERNAME", "SMTP_PASSWORD", "NOTIFY_TO"))


def browser_email() -> Email | None:
    return None if environment_email() else current().email


def save_app_password(actor: str, password: str | None) -> None:
    with _write() as conn:
        conn.execute("UPDATE installation SET app_password = ?, password_actor = ? WHERE id = 1",
                     (password, actor if password else None))


def save_email(email: Email | None) -> None:
    value = json.dumps(asdict(email)) if email else None
    with _write() as conn:
        conn.execute("UPDATE installation SET email = ? WHERE id = 1", (value,))
