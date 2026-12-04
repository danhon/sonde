"""One email for all enrolled bots' prior Pacific calendar day."""

from __future__ import annotations

import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from email.policy import SMTP
from html import escape
from urllib.parse import quote

import aiosmtplib

from sonde.bot_accounts import DID, PACIFIC, covers, day_bounds
from sonde.config import settings
from sonde.db import bot_analytics as analytics
from sonde.db import store
from sonde.notify import email_html as h
from sonde.notify.alerts import why_notable
from sonde.notify.interaction_alerts import post_link

log = logging.getLogger("sonde.bot_digest")

KINDS = (
    ("like", "likes", "liked a post"),
    ("repost", "reposts", "reposted a post"),
    ("quote", "quotes", "quoted a post"),
    ("reply", "replies", "replied"),
    ("mention", "mentions", "mentioned this bot"),
)
VERBS = {kind: verb for kind, _, verb in KINDS}
POST_URI = re.compile(
    rf"at://({DID.pattern}|[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)"
    r"/app\.bsky\.feed\.post/([A-Za-z0-9._~:-]+)"
)


@dataclass
class BotReport:
    did: str
    name: str
    counts: Counter[str]
    published: int
    examples: list[tuple[dict, list[str]]]
    problems: list[str]

    def url(self, day: date) -> str:
        return f"https://{settings.service_host}/bots/{quote(self.did, safe=':')}?day={day}"

    def totals(self) -> str:
        parts = [
            f"{self.counts[kind]:,} {kind if self.counts[kind] == 1 else plural}"
            for kind, plural, _ in KINDS
        ]
        parts.append(f"{self.published:,} published {'post' if self.published == 1 else 'posts'}")
        return " · ".join(parts)


async def gather(day: date) -> list[BotReport]:
    start, end = day_bounds(day)
    reports = []
    for account in await analytics.accounts():
        if not account["active"]:
            continue
        did = account["did"]
        events = await analytics.activity(did, start, end)
        posts = await analytics.posts(did, start, end)
        problems = []
        if datetime.fromisoformat(account["enrolled_at"]) < end:
            intervals = await analytics.coverage(did)
            missing = [stream for stream in ("interactions", "posts")
                       if not covers(intervals, stream, start, end)]
            if missing:
                problems.append(f"Incomplete coverage for {' and '.join(missing)}.")
            attempt = account["last_attempt_at"]
            if attempt and account["last_error"] and start <= datetime.fromisoformat(attempt) < end:
                problems.append("The latest collection attempt failed during this report day.")
        elif not (events or posts):
            continue

        examples = []
        for event in sorted(events, key=lambda row: row["occurred_at"], reverse=True):
            if reasons := why_notable(event):
                examples.append((event, reasons))
                if len(examples) == 3:
                    break
        reports.append(BotReport(
            did, account["label"] or account["handle"] or did,
            Counter(event["kind"] for event in events), len(posts), examples, problems,
        ))
    return reports


def _example_fact(event: dict, reasons: list[str]) -> str:
    return f"{VERBS[event['kind']]} · {', '.join(reasons)}"


def _example_url(event: dict) -> str:
    for uri in (event.get("uri"), event.get("subject_uri")):
        if uri and (match := POST_URI.fullmatch(uri)):
            authority, key = match.groups()
            if key not in (".", ".."):
                return post_link(f"at://{quote(authority, safe=':')}/app.bsky.feed.post/{key}")
    return f"https://bsky.app/profile/{quote(event['actor_did'], safe=':')}"


def render_text(day: date, reports: list[BotReport]) -> str:
    lines = [f"Bot digest for {day} (Pacific time)", ""]
    for report in reports:
        lines.extend([report.name, report.totals()])
        lines.extend(report.problems)
        for event, reasons in report.examples:
            handle = event.get("handle") or event["actor_did"]
            name = event.get("display_name")
            who = f"{name} (@{handle})" if name else f"@{handle}"
            lines.append(f"  {who} · {_example_fact(event, reasons)}")
            lines.append(f"    {_example_url(event)}")
        lines.extend([report.url(day), ""])
    return "\n".join(lines)


def render_html(day: date, reports: list[BotReport]) -> str:
    out = [h.page("Bot digest"), h.headline("Bot digest", f"{day} · Pacific time")]
    for report in reports:
        out.append(f'<tr><td style="padding:6px 2px 4px;">{h.kicker(report.name)}</td></tr>')
        if report.problems:
            out.extend(h.callout("NEEDS ATTENTION", report.problems))
        out.append(
            f'<tr><td><table role="presentation" width="100%" cellpadding="0" '
            f'cellspacing="0" border="0" style="background:{h.CARD};border:1px solid {h.RULE};'
            f'border-radius:8px;margin:0 0 14px;"><tr><td colspan="2" '
            f'style="font:13px/1.6 {h.SANS};color:{h.INK};padding:12px 14px;">'
            f'{escape(report.totals())}</td></tr>'
        )
        for event, reasons in report.examples:
            person = {
                "handle": event.get("handle") or event["actor_did"],
                "display_name": event.get("display_name"),
                "verified_status": event.get("verified_status"),
            }
            out.append(h.person_row(
                person, {}, fact=_example_fact(event, reasons), compact=True,
                compact_href=_example_url(event),
            ))
        out.append(
            f'<tr><td colspan="2" style="font:13px/1.6 {h.SANS};padding:4px 14px 12px;">'
            f'<a href="{escape(report.url(day))}" style="color:{h.RED};">View dated report</a>'
            f'</td></tr></table></td></tr>'
        )
    out.append(h.close(f"https://{settings.service_host}/bots"))
    return "\n".join(out)


def build_message(day: date, reports: list[BotReport]) -> EmailMessage:
    message = EmailMessage(policy=SMTP.clone(cte_type="7bit"))
    message["Subject"] = f"sonde: Bot digest · {day}"
    message["From"] = settings.smtp_username
    message["To"] = settings.notify_to
    message.set_content(render_text(day, reports))
    return h.attach(message, render_html(day, reports), {})


async def _claim(day: date) -> bool:
    # Persist before SMTP. A process can lose the SMTP reply after the server
    # accepted the message, so a failed or interrupted send keeps its claim.
    db = await store.connect()
    async with db.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO NOTHING",
        (f"bot_digest_claim:{day}", store.utcnow()),
    ) as cursor:
        claimed = cursor.rowcount == 1
    await db.commit()
    return claimed


async def run_digest(now: datetime | None = None) -> dict:
    local_now = (now or datetime.now(timezone.utc)).astimezone(PACIFIC)
    day = local_now.date() - timedelta(days=1)
    run_id = await store.start_run("bot_digest")
    sent = False
    skipped = None
    try:
        reports = await gather(day)
        interactions = sum(report.counts.total() for report in reports)
        problems = sum(len(report.problems) for report in reports)
        if not (interactions or problems):
            skipped = "nothing to report"
        elif not settings.smtp_configured:
            skipped = "SMTP not configured"
            log.warning("Bot digest for %s had content but SMTP is not configured", day)
        else:
            message = build_message(day, reports)
            if await _claim(day):
                await aiosmtplib.send(
                    message,
                    hostname=settings.smtp_host,
                    port=settings.smtp_port,
                    username=settings.smtp_username,
                    password=settings.smtp_password,
                    use_tls=settings.smtp_port == 465,
                    start_tls=settings.smtp_port != 465,
                )
                sent = True
            else:
                skipped = "delivery already claimed"
        await store.finish_run(run_id, status="ok", completed=1)
    except Exception as exc:
        await store.finish_run(run_id, status="failed", error=str(exc))
        log.exception("Bot digest for %s failed", day)
        raise
    return {
        "status": "ok", "kind": "bot_digest", "day": day.isoformat(),
        "sent": sent, "interactions": interactions, "problems": problems, "skipped": skipped,
    }
