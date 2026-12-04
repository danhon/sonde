"""Read-only reports for enrolled Bluesky accounts."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Annotated, Literal
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from sonde.bot_accounts import PACIFIC, configured_accounts, covers, day_bounds
from sonde.config import settings
from sonde.db import bot_analytics
from sonde.notify.interaction_alerts import post_link

KINDS = {"like": "Likes", "repost": "Reposts", "quote": "Quotes", "reply": "Replies",
         "mention": "Mentions"}
POST_KINDS = {"original": "Original posts", "quote": "Quote posts", "reply": "Replies"}
STREAMS = {"interactions": "Interaction coverage", "posts": "Post coverage"}
REPORT_DAYS = 30
PAGE_SIZE = 25

InteractionKind = Literal["like", "repost", "quote", "reply", "mention"]
PostKind = Literal["original", "quote", "reply"]


def _timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def _pacific_label(value: str) -> str:
    return _timestamp(value).astimezone(PACIFIC).strftime("%Y-%m-%d %H:%M %Z")


def _report_days(today: date, selected_day: date | None = None) -> list[date]:
    start = max(1, today.toordinal() - REPORT_DAYS + 1)
    end = today.toordinal()
    if selected_day and selected_day.toordinal() < start:
        return _report_days(selected_day)
    return [date.fromordinal(ordinal) for ordinal in range(start, end + 1)]


def _coverage_status(rows: list[dict], stream: str, start: datetime, end: datetime) -> str:
    if covers(rows, stream, start, end):
        return "Covered"
    for row in rows:
        if row["stream"] == stream:
            overlap_start = max(start, _timestamp(row["starts_at"]))
            overlap_end = min(end, _timestamp(row["ends_at"]))
            if overlap_start < overlap_end:
                return "Partial"
    return "Unknown"


def _daily_coverage(days: list[date], coverage: list[dict]) -> dict[str, list[str]]:
    return {
        stream: [_coverage_status(coverage, stream, *day_bounds(day)) for day in days]
        for stream in STREAMS
    }


def _account_view(account: dict) -> dict:
    if not account["active"]:
        status = "Collection paused"
    elif account["last_error"]:
        status = "Collection issue"
    elif account["last_sync_at"]:
        status = "Collecting"
    else:
        status = "Awaiting first collection"
    return {
        **account,
        "status": status,
        "path": "/bots/" + quote(account["did"], safe=":"),
        "profile_url": "https://bsky.app/profile/" + quote(account["did"], safe=":"),
        "last_sync_label": _pacific_label(account["last_sync_at"]) if account["last_sync_at"] else None,
        "last_attempt_label": (
            _pacific_label(account["last_attempt_at"]) if account["last_attempt_at"] else None
        ),
    }


def _bluesky_post(uri: str | None) -> str | None:
    if uri and uri.startswith("at://"):
        link = post_link(uri)
        if link.startswith("https://bsky.app/profile/"):
            return link
    return None


def _events_by_post(events: list[dict]) -> dict[str, list[datetime]]:
    by_post = defaultdict(list)
    for row in events:
        if row["subject_uri"]:
            by_post[row["subject_uri"]].append(_timestamp(row["occurred_at"]))
    return by_post


def _first_day_median(
    posts: list[dict], events: list[dict], coverage: list[dict], now: datetime,
) -> tuple[float | None, int]:
    by_post = _events_by_post(events)
    responses = []
    for post in posts:
        published = _timestamp(post["published_at"])
        deadline = published + timedelta(days=1)
        if deadline <= now and covers(coverage, "interactions", published, deadline):
            responses.append(sum(published <= t < deadline for t in by_post[post["uri"]]))
    return (median(responses), len(responses)) if responses else (None, 0)


def _events_view(events: list[dict]) -> list[dict]:
    return [
        {
            **row,
            "time": _pacific_label(row["occurred_at"]),
            "actor_url": "https://bsky.app/profile/" + quote(row["actor_did"], safe=":"),
            "event_url": _bluesky_post(row["uri"]),
            "subject_url": _bluesky_post(row["subject_uri"]),
        }
        for row in events
    ]


def _page(rows: list[dict], number: int) -> dict:
    last = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    number = min(number, last)
    start = (number - 1) * PAGE_SIZE
    return {"rows": rows[start:start + PAGE_SIZE], "total": len(rows), "number": number, "last": last}


def _report_link(path: str, query: dict, fragment: str = "") -> str:
    params = urlencode({key: value for key, value in query.items() if value is not None})
    return path + ("?" + params if params else "") + ("#" + fragment if fragment else "")


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter(prefix="/bots")

    @router.get("", response_class=HTMLResponse)
    async def bots(request: Request) -> HTMLResponse:
        now = datetime.now(timezone.utc)
        days = _report_days(now.astimezone(PACIFIC).date())
        start, _ = day_bounds(days[0])
        enrolled = await bot_analytics.accounts()
        configured, configuration_issues = configured_accounts()
        enrolled_dids = {account["did"] for account in enrolled}
        summaries = []
        for account in enrolled:
            did = account["did"]
            events = await bot_analytics.activity(did, start, now)
            posts = await bot_analytics.posts(did, start, now)
            coverage = await bot_analytics.coverage(did)
            daily = _daily_coverage(days, coverage)
            median_responses, median_posts = _first_day_median(posts, events, coverage, now)
            summaries.append({
                **_account_view(account),
                "counts": Counter(row["kind"] for row in events),
                "actors": len({row["actor_did"] for row in events}),
                "posts": len(posts),
                "median_responses": median_responses,
                "median_posts": median_posts,
                "covered_days": daily["interactions"].count("Covered"),
                "covered_post_days": daily["posts"].count("Covered"),
            })
        return templates.TemplateResponse(request=request, name="bot_analytics.html", context={
            "settings": settings,
            "days": days,
            "accounts": summaries,
            "pending": [account.label for account in configured if account.did not in enrolled_dids],
            "configuration_issues": configuration_issues,
            "kinds": KINDS,
        })

    @router.get("/{did}", response_class=HTMLResponse)
    async def bot(
        request: Request, did: str, day: date | None = None, kind: InteractionKind | None = None,
        post: str | None = None, post_kind: PostKind | None = None,
        page: Annotated[int, Query(ge=1)] = 1, post_page: Annotated[int, Query(ge=1)] = 1,
    ) -> HTMLResponse:
        account = next((row for row in await bot_analytics.accounts() if row["did"] == did), None)
        if account is None:
            raise HTTPException(status_code=404, detail="Unknown bot account")
        selected_post = await bot_analytics.post(did, post) if post else None
        if post and not selected_post:
            raise HTTPException(status_code=404, detail="Unknown post for this bot")

        now = datetime.now(timezone.utc)
        today = now.astimezone(PACIFIC).date()
        if day and day > today:
            raise HTTPException(status_code=422, detail="Choose a day through today in Pacific time")
        days = _report_days(today, day)
        start, _ = day_bounds(days[0])
        _, end = day_bounds(days[-1])
        end = min(now, end)
        coverage = await bot_analytics.coverage(did)
        daily = _daily_coverage(days, coverage)
        publication_rows = await bot_analytics.posts(did, start, end)
        # A post published near the end of a historical report can complete its
        # first 24 hours the next day, outside the interactions plot.
        events = await bot_analytics.activity(did, start, min(now, end + timedelta(days=1)))
        report_events = [row for row in events if _timestamp(row["occurred_at"]) < end]
        by_day = defaultdict(Counter)
        for row in report_events:
            local_day = _timestamp(row["occurred_at"]).astimezone(PACIFIC).date()
            by_day[local_day][row["kind"]] += 1

        counts = Counter(row["kind"] for row in report_events)
        eligible_posts = [row for row in publication_rows if not post_kind or row["kind"] == post_kind]
        median_responses, median_posts = _first_day_median(eligible_posts, events, coverage, now)
        display_posts = eligible_posts
        display_events = report_events
        if day:
            day_start, day_end = day_bounds(day)
            display_events = [
                row for row in display_events if day_start <= _timestamp(row["occurred_at"]) < day_end
            ]
            display_posts = [
                row for row in display_posts if day_start <= _timestamp(row["published_at"]) < day_end
            ]
        elif selected_post:
            display_events = await bot_analytics.activity(
                did, _timestamp(selected_post["published_at"]), now,
            )
        display_events = [
            row for row in display_events
            if (not kind or row["kind"] == kind) and (not post or row["subject_uri"] == post)
        ]

        event_page = _page(sorted(display_events, key=lambda row: _timestamp(row["occurred_at"]),
                                  reverse=True), page)
        event_page["rows"] = _events_view(event_page["rows"])
        publication_page = _page(sorted(display_posts, key=lambda row: _timestamp(row["published_at"]),
                                        reverse=True), post_page)
        publication_page["rows"] = [
            {**row, "time": _pacific_label(row["published_at"]), "url": _bluesky_post(row["uri"])}
            for row in publication_page["rows"]
        ]

        view = _account_view(account)
        query = {"day": day, "kind": kind, "post": post, "post_kind": post_kind}

        def link(fragment: str = "", **overrides) -> str:
            return _report_link(view["path"], {**query, **overrides}, fragment)

        coverage_start = {}
        for row in coverage:
            stream = row["stream"]
            starts_at = row["starts_at"]
            if stream not in coverage_start or _timestamp(starts_at) < _timestamp(coverage_start[stream]):
                coverage_start[stream] = starts_at

        return templates.TemplateResponse(request=request, name="bot_detail.html", context={
            "settings": settings,
            "account": view,
            "today": today,
            "days": days,
            "day": day,
            "kind": kind,
            "post_kind": post_kind,
            "selected_post": selected_post,
            "kinds": KINDS,
            "post_kinds": POST_KINDS,
            "streams": STREAMS,
            "counts": counts,
            "actors": len({row["actor_did"] for row in report_events}),
            "post_count": len(publication_rows),
            "median_responses": median_responses,
            "median_posts": median_posts,
            "daily_coverage": daily,
            "coverage_since": {stream: _pacific_label(value) for stream, value in coverage_start.items()},
            "series": {key: [by_day[the_day][key] for the_day in days] for key in KINDS},
            "event_page": event_page,
            "publication_page": publication_page,
            "link": link,
        })

    return router
