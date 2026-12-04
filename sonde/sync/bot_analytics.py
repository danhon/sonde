"""Read each bot's notification history and author feed with its own session."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx

from sonde import bot_accounts
from sonde.api.auth import Authenticator, Session
from sonde.api.client import BlueskyClient, RateLimited, shared_limiter
from sonde.api.graph import batched, get_profiles
from sonde.config import settings
from sonde.db import bot_analytics as reports
from sonde.sync.interactions import INTERESTING

log = logging.getLogger("sonde.bot_analytics")

PAGE_SIZE = 100
# When the feed is empty or has only just become active, successive 15-minute
# polls have no shared record to prove continuity. Beyond this margin, require
# retained history to cross the previous scan before bridging an outage.
ADJACENT_POLLS = timedelta(hours=2)
POST_TYPE = "app.bsky.feed.post"
_AT_URI = re.compile(rf"at://({bot_accounts.DID.pattern})/([A-Za-z0-9.-]+)/([A-Za-z0-9._~:-]+)")
_HANDLE = re.compile(r"(?=.{1,253}$)(?:[A-Za-z0-9-]{1,63}\.)+[A-Za-z][A-Za-z0-9-]{0,62}")
_TOKEN = re.compile(r"[A-Za-z0-9_.-]+")


class _BotAuthenticator(Authenticator):
    async def _post(self, method: str, *, json: dict | None = None,
                    token: str | None = None) -> dict | None:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        await shared_limiter().acquire()
        try:
            async with httpx.AsyncClient(
                timeout=settings.http_timeout_seconds, transport=self._transport,
                follow_redirects=False,
            ) as client:
                response = await client.post(
                    f"{self.pds}/xrpc/{method}", json=json or {}, headers=headers,
                )
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError):
            # Neither remote bodies nor transport details belong in logs or status.
            self.last_error = "Could not authenticate with the bot app password"
            return None
        if not isinstance(data, dict) or data.get("did") != self.identifier:
            self.last_error = "Bluesky session DID did not match the configured account"
            return None
        for name in ("accessJwt", "refreshJwt"):
            if not isinstance(data.get(name), str) or not _TOKEN.fullmatch(data[name]):
                self.last_error = "Bluesky returned an invalid bot session"
                return None
        handle = data.get("handle")
        if not isinstance(handle, str) or not _HANDLE.fullmatch(handle) or handle in (
            self.password, data["accessJwt"], data["refreshJwt"],
        ):
            data["handle"] = self.session.handle if self.session else ""
        return data

    async def _login(self) -> None:
        data = await self._post(
            "com.atproto.server.createSession",
            json={"identifier": self.identifier, "password": self.password},
        )
        if data is None:
            self.session = None
            return
        self.session = Session(
            did=data["did"], handle=data["handle"], access_jwt=data["accessJwt"],
            refresh_jwt=data["refreshJwt"],
        )
        self.last_error = None


_sessions: dict[str, _BotAuthenticator] = {}


def _session_for(account: bot_accounts.BotAccount, password: str,
                 transport: httpx.AsyncBaseTransport | None) -> _BotAuthenticator:
    auth = _sessions.get(account.did)
    if (auth is None or auth.password != password or auth.pds != account.pds.rstrip("/")
            or auth._transport is not transport):
        auth = _sessions[account.did] = _BotAuthenticator(
            account.did, password, pds=account.pds, transport=transport,
        )
    return auth


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _profile(view: dict) -> dict:
    profile = {"did": view["did"]}
    for field in ("handle", "displayName", "avatar"):
        if isinstance(view.get(field), str):
            profile[field] = view[field]
    labels = view.get("labels")
    if isinstance(labels, list):
        profile["labels"] = [{"val": label["val"]} for label in labels
                             if isinstance(label, dict) and isinstance(label.get("val"), str)]
    verification = view.get("verification")
    if isinstance(verification, dict):
        profile["verification"] = {field: verification[field]
                                   for field in ("verifiedStatus", "trustedVerifierStatus")
                                   if isinstance(verification.get(field), str)}
    followers = view.get("followersCount")
    if type(followers) is int and 0 <= followers <= 2**53 - 1:
        profile["followersCount"] = followers
    return profile


def _datetime(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _uri(value: object, *, did: str | None = None,
         collection: str | None = None) -> str | None:
    match = _AT_URI.fullmatch(value) if isinstance(value, str) else None
    if match is None or (did is not None and match[1] != did):
        return None
    if collection is not None and match[2] != collection:
        return None
    return match[0]


def _parent(record: dict) -> object:
    return _object(_object(record.get("reply")).get("parent")).get("uri")


def _subject(note: dict, kind: str, did: str) -> str | None:
    if kind in ("reply", "mention"):
        # A notification for a thread participant can name their root post.
        # The immediate parent is the only post receiving that reply.
        parent = _parent(_object(note.get("record")))
        return _uri(parent, did=did, collection=POST_TYPE)
    return _uri(note.get("reasonSubject"), did=did, collection=POST_TYPE)


@dataclass
class _Pages:
    rows: list[dict] = field(default_factory=list)
    authors: dict[str, dict] = field(default_factory=dict)
    oldest: datetime | None = None
    starts_at: datetime | None = None
    error: str | None = None


def _notification(item: dict, indexed_at: datetime | None, did: str, pages: _Pages) -> None:
    kind = item.get("reason")
    if not isinstance(kind, str) or kind not in INTERESTING:
        return
    author = _object(item.get("author"))
    actor_did = author.get("did")
    if actor_did == did:
        return
    uri = _uri(item.get("uri"))
    if indexed_at is None or not isinstance(actor_did, str) or not bot_accounts.DID.fullmatch(actor_did) or not uri:
        pages.error = "Bluesky returned a malformed notification"
        return
    pages.rows.append({"uri": uri, "kind": kind, "actor_did": actor_did,
                       "subject_uri": _subject(item, kind, did), "occurred_at": indexed_at})
    pages.authors.setdefault(actor_did, _profile(author))


def _post(item: dict, indexed_at: datetime | None, did: str, pages: _Pages) -> None:
    reason = _object(item.get("reason"))
    if reason.get("$type") in ("app.bsky.feed.defs#reasonRepost", "app.bsky.feed.defs#reasonPin"):
        return
    post = _object(item.get("post"))
    if _object(post.get("author")).get("did") != did:
        return
    record = _object(post.get("record"))
    uri = _uri(post.get("uri"), did=did, collection=POST_TYPE)
    created_at = _datetime(record.get("createdAt"))
    published_at = min(indexed_at, created_at) if indexed_at and created_at else indexed_at or created_at
    body = record.get("text")
    if uri is None or published_at is None or not isinstance(body, str):
        pages.error = "Bluesky returned a malformed bot post"
        return
    embed = _object(_object(record.get("embed")).get("record"))
    quoted = embed.get("uri") or _object(embed.get("record")).get("uri")
    if _object(record.get("reply")):
        kind = "reply"
    elif _uri(quoted, collection=POST_TYPE):
        kind = "quote"
    else:
        kind = "original"
    pages.rows.append({"uri": uri, "kind": kind, "text": body, "published_at": published_at})


def _feed_indexed_at(item: dict) -> datetime | None:
    reason = _object(item.get("reason"))
    if reason.get("$type") == "app.bsky.feed.defs#reasonRepost":
        # An old post reposted just now takes its place in the feed by the
        # repost's time. The quoted post's timestamp cannot close coverage.
        return _datetime(reason.get("indexedAt"))
    if reason.get("$type") == "app.bsky.feed.defs#reasonPin":
        return None
    return _datetime(_object(item.get("post")).get("indexedAt"))


async def _walk(client: BlueskyClient, stream: str, did: str, *, now: datetime,
                previous: datetime | None, max_pages: int) -> _Pages:
    pages = _Pages()
    if stream == "interactions":
        method, key = "app.bsky.notification.listNotifications", "notifications"
        params: dict = {"limit": PAGE_SIZE, "priority": False}
    else:
        method, key = "app.bsky.feed.getAuthorFeed", "feed"
        params = {"limit": PAGE_SIZE, "actor": did, "filter": "posts_with_replies"}
    cursors: set[str] = set()

    for _ in range(max_pages):
        try:
            payload = await client.xrpc(method, params)
        except httpx.HTTPStatusError as exc:
            pages.error = f"Bluesky returned HTTP {exc.response.status_code}"
            if exc.response.status_code == 401 and (auth := _sessions.get(did)):
                auth.session = None
            return pages
        except (httpx.RequestError, RateLimited, ValueError, PermissionError):
            pages.error = "Could not read the Bluesky API"
            return pages
        items = _object(payload).get(key)
        if not isinstance(items, list):
            pages.error = "Bluesky returned an invalid page"
            return pages
        for value in items:
            if not isinstance(value, dict):
                pages.error = "Bluesky returned an invalid page item"
                continue
            if stream == "interactions":
                indexed_at = _datetime(value.get("indexedAt"))
                _notification(value, indexed_at, did, pages)
            else:
                indexed_at = _feed_indexed_at(value)
                _post(value, indexed_at, did, pages)
            if indexed_at is not None:
                pages.oldest = min(pages.oldest or indexed_at, indexed_at)

        # Read the whole boundary page, including timestamp ties. Network
        # cursors remain the only end signal for historical imports.
        if previous and pages.oldest and pages.oldest < previous:
            if not pages.error:
                pages.starts_at = previous
            return pages
        cursor = payload.get("cursor")
        if cursor is None or cursor == "":
            if pages.error:
                return pages
            if previous and (pages.oldest == previous or now - previous <= ADJACENT_POLLS):
                pages.starts_at = previous
            else:
                pages.starts_at = min(pages.oldest or now, now)
            return pages
        if not isinstance(cursor, str) or cursor in cursors:
            pages.error = "Bluesky returned an invalid or repeating cursor"
            return pages
        cursors.add(cursor)
        params["cursor"] = cursor

    if not pages.error:
        # The cursor can still lead to events tied at the oldest timestamp.
        # Claim the newer span only, and resume the next poll from its end.
        if pages.oldest and pages.oldest < now:
            pages.starts_at = pages.oldest + timedelta(microseconds=1)
        pages.error = "Page limit reached; earlier coverage is incomplete"
    return pages


async def _refresh_authors(client: BlueskyClient, pages: _Pages, now: datetime) -> None:
    # The email covers the previous Pacific day. Limit count lookups during
    # historical imports to the actors who can appear in a near-term digest.
    recent = now - timedelta(days=2)
    dids = list(dict.fromkeys(row["actor_did"] for row in pages.rows if row["occurred_at"] >= recent))
    before = now - timedelta(days=settings.follower_count_max_age_days)
    needing = await reports.actors_needing_counts(dids, before)
    for batch in batched(needing, settings.profiles_batch):
        try:
            found, _ = await get_profiles(client, batch)
        except (httpx.HTTPError, RateLimited, PermissionError, ValueError, TypeError, AttributeError):
            log.warning("Could not refresh follower counts for bot interaction authors")
            return
        for did in batch:
            if did in found:
                pages.authors[did].update(_profile(found[did]))


async def _collect_account(account: bot_accounts.BotAccount, now: datetime, max_pages: int,
                           transport: httpx.AsyncBaseTransport | None) -> str | None:
    password = account.password
    if not password:
        _sessions.pop(account.did, None)
        await reports.finish_collection(account.did, now, error="Bot app password is unset")
        return "Bot app password is unset"

    auth = _session_for(account, password, transport)
    if not await auth.token():
        error = auth.last_error or "Could not authenticate with the bot app password"
        await reports.finish_collection(account.did, now, error=error)
        return error

    errors: list[str] = []
    coverage = await reports.coverage(account.did)
    async with BlueskyClient(transport=transport, read_auth=auth) as client:
        for stream in ("interactions", "posts"):
            prior = [_datetime(row["ends_at"]) for row in coverage if row["stream"] == stream]
            previous = max((end for end in prior if end is not None), default=None)
            pages = await _walk(client, stream, account.did, now=now, previous=previous,
                                max_pages=max_pages)
            if stream == "interactions" and pages.authors:
                await _refresh_authors(client, pages, now)
            starts_at = pages.starts_at
            await reports.save_collection(
                account.did, stream, pages.rows, actors=list(pages.authors.values()),
                starts_at=starts_at, ends_at=now if starts_at is not None else None,
            )
            error = pages.error
            if not error and previous and starts_at and starts_at > previous:
                error = "Available history did not reach the previous collection"
            if error:
                errors.append(f"{stream.title()} — {error}")

    error = " / ".join(errors) or None
    handle = (auth.session.handle or None) if auth.session else None
    await reports.finish_collection(account.did, now, handle=handle, error=error)
    return error


async def collect(*, transport: httpx.AsyncBaseTransport | None = None,
                  now: datetime | None = None, max_pages: int | None = None) -> dict:
    """Collect the independently authenticated streams of configured bot accounts."""
    accounts, errors = bot_accounts.configured_accounts()
    now = now or datetime.now(timezone.utc)
    max_pages = max(1, settings.interaction_max_pages if max_pages is None else max_pages)
    await reports.sync_accounts(accounts, now)
    for did in _sessions.keys() - {account.did for account in accounts}:
        _sessions.pop(did, None)

    failed = 0
    for account in accounts:
        try:
            error = await _collect_account(account, now, max_pages, transport)
        except Exception as exc:
            # A malformed response or temporary failure of one account should
            # leave the remaining bots collectible without exposing credentials.
            log.warning("Bot collection failed for %s (%s)", account.did, type(exc).__name__)
            error = "Could not complete bot collection"
            await reports.finish_collection(account.did, now, error=error)
        failed += int(error is not None)

    status = "ok"
    if failed or errors:
        status = "partial" if failed < len(accounts) else "failed"
    return {"status": status, "accounts": len(accounts), "failed": failed, "errors": errors}
