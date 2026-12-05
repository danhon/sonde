"""Daily email digest.

Sent once a day at 14:00 America/Los_Angeles. Two decisions shape what goes in
it:

**It reports, it does not editorialise.** Every figure is one already stored;
nothing is inferred for the email that isn't true in the app.

**A quiet day sends nothing, but a broken day always sends.** A daily "nothing
happened" email trains you to ignore the one that matters. But silence is
ambiguous — did nothing happen, or did the app die? — so health problems send
regardless of whether there is follower news, and the digest always states when
the last successful sweep was.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from html import escape

from sonde.config import settings
from sonde.db import store
from sonde.notify import smtp
from sonde.notify import email_html as h
from sonde.notify.avatars import avatars
from sonde.notify.interaction_alerts import describe as describe_interaction
from sonde.notify.interaction_alerts import post_link
from sonde.notify.interaction_alerts import subject as interaction_counts

log = logging.getLogger("sonde.digest")

# A sweep every 6h; more than this since the last good one means something is wrong.
STALE_SYNC_HOURS = 14


@dataclass
class Digest:
    arrivals: list[dict] = field(default_factory=list)
    departures: list[dict] = field(default_factory=list)
    returns: list[dict] = field(default_factory=list)
    renames: list[dict] = field(default_factory=list)
    # Notable likes and reposts of the operator's posts, oldest first (sonde#11).
    notable_interactions: list[dict] = field(default_factory=list)
    # Cached first lines of those posts; a post never fetched is absent.
    previews: dict[str, str | None] = field(default_factory=dict)
    counts: dict = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    last_sync_hours: float | None = None
    since: str = ""

    @property
    def has_follower_news(self) -> bool:
        """Departures don't count: the digest only reports additions and the total."""
        return bool(self.arrivals or self.returns or self.renames)

    @property
    def has_important_arrivals(self) -> bool:
        return any(person.get("standing_reason") for group in (self.arrivals, self.returns)
                   for person in group)

    @property
    def has_news(self) -> bool:
        return self.has_follower_news or bool(self.notable_interactions)

    @property
    def worth_sending(self) -> bool:
        """Quiet days stay quiet; broken days always speak up."""
        return self.has_news or bool(self.problems)

    @property
    def subject(self) -> str:
        if self.problems and not self.has_news:
            return f"sonde: {len(self.problems)} thing(s) need attention"
        parts = [f"+{len(self.arrivals)}"] if self.arrivals else []
        if self.notable_interactions:
            # Counts only, as in the alert: the subject shows on a lock screen.
            parts.append(interaction_counts(self.notable_interactions)
                         .removeprefix("sonde: "))
        summary = " · ".join(parts) or "no change"
        warn = f" · {len(self.problems)} warning(s)" if self.problems else ""
        return f"sonde: {summary} · {self.counts.get('tracked', 0):,} followers{warn}"


async def gather(hours: int = 24) -> Digest:
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)
    since_iso = since.isoformat(timespec="seconds")

    digest = Digest(since=since_iso)
    digest.counts = await store.counts()

    events = await store.events_since(since_iso)
    by_kind: dict[str, list[dict]] = {}
    for event in events:
        by_kind.setdefault(event["event"], []).append(event)

    digest.arrivals = by_kind.get("followed", [])
    digest.departures = sorted(
        by_kind.get("departed", []),
        key=lambda e: (e.get("followers_count") or 0), reverse=True,
    )
    digest.returns = by_kind.get("returned", [])
    digest.renames = by_kind.get("handle_changed", [])

    if digest.arrivals or digest.returns:
        from sonde.db.important_followers import important_arrivals

        reasons = {row["did"]: row["reason"] for row in await important_arrivals(since, now)}
        for person in digest.arrivals + digest.returns:
            if person["did"] in reasons:
                person["standing_reason"] = reasons[person["did"]]
    digest.arrivals.sort(
        key=lambda person: (bool(person.get("standing_reason")), person.get("influence_score") or 0),
        reverse=True,
    )
    digest.returns.sort(key=lambda person: bool(person.get("standing_reason")), reverse=True)

    # The same window as the follower events, so "yesterday" means one thing.
    digest.notable_interactions = await store.notable_interactions_since(since_iso)
    digest.previews = await store.post_previews(
        sorted({r["subject"] for r in digest.notable_interactions if r.get("subject")})
    )

    # Health. These are the things that fail silently.
    age = await store.last_sync_age_seconds()
    digest.last_sync_hours = round(age / 3600, 1) if age is not None else None
    if age is None:
        digest.problems.append("No sweep has ever completed successfully.")
    elif age > STALE_SYNC_HOURS * 3600:
        digest.problems.append(
            f"Last successful sweep was {digest.last_sync_hours:.0f}h ago — "
            f"expected one every {settings.full_sweep_hours}h."
        )

    needs_review = await store.get_meta("needs_review_count")
    if needs_review:
        digest.problems.append(
            f"A sweep was held for review: it would have marked {needs_review} "
            f"followers as departed, above the safety threshold. No events were "
            f"written. Accept or investigate on /settings."
        )

    # The digest is the backstop for alerting, so it has to say when alerting
    # gave up — otherwise a dead mailer looks exactly like a quiet week.
    # Only those given up within this digest's window, so each is reported
    # once rather than in every digest from then on.
    abandoned = await store.abandoned_alerts(since_iso=since_iso)
    if abandoned:
        handles = ", ".join(f"@{a['handle']}" for a in abandoned[:5] if a["handle"])
        digest.problems.append(
            f"{len(abandoned)} arrival alert(s) were abandoned in the last "
            f"{hours} hours after repeated send failures"
            f"{' — ' + handles if handles else ''}. Only the instant email was "
            f"lost; the arrivals are on /changes."
        )
    given_up = await store.abandoned_interaction_alerts(since_iso=since_iso)
    if given_up:
        handles = ", ".join(
            sorted({f"@{a['handle']}" for a in given_up if a["handle"]})[:5])
        digest.problems.append(
            f"{len(given_up)} like and repost alert(s) were abandoned in the "
            f"last {hours} hours after repeated send failures"
            f"{' — ' + handles if handles else ''}. Only the instant email was "
            f"lost; those from the last {hours} hours are listed below."
        )

    for run in await store.recent_runs(12):
        if run["status"] == "failed":
            digest.problems.append(
                f"The last {run['kind']} run failed: {(run['error'] or '')[:120]}"
            )
            break

    from sonde.api.auth import authenticator

    status = authenticator.status()
    if status["configured"] and not status["authenticated"]:
        digest.problems.append(
            f"Bluesky app password is set but not authenticating"
            f"{' — ' + status['error'] if status['error'] else ''}. "
            f"Follow dates and exact relevance are being skipped."
        )
    return digest


def _person_url(person: dict) -> str | None:
    did = person.get("did")
    return f"https://{settings.service_host}/followers/{did}" if did else None


def _line(person: dict) -> str:
    handle = person.get("handle") or person.get("did", "?")
    name = person.get("display_name") or ""
    followers = person.get("followers_count")
    score = person.get("influence_score")
    bits = [f"@{handle}"]
    if name:
        bits.append(name)
    if reason := person.get("standing_reason"):
        return " · ".join([*bits, reason])
    if followers is not None:
        bits.append(f"{followers:,} followers")
    if score is not None:
        bits.append(f"score {score:.0f}")
    if person.get("verified_status") == "valid":
        bits.append("verified")
    return " · ".join(bits)


def _line_html(person: dict) -> str:
    handle = person.get("handle") or person.get("did", "?")
    name = person.get("display_name") or ""
    followers = person.get("followers_count")
    score = person.get("influence_score")
    url = _person_url(person)
    label = f"@{escape(handle)}"
    bits = [f'<a href="{escape(url)}">{label}</a>' if url else label]
    if name:
        bits.append(escape(name))
    if followers is not None:
        bits.append(f"{followers:,} followers")
    if score is not None:
        bits.append(f"score {score:.0f}")
    if person.get("verified_status") == "valid":
        bits.append("verified")
    return " · ".join(bits)


NOTABLE_TITLE = "NOTABLE LIKES AND REPOSTS YESTERDAY"


def _important_arrivals_url() -> str:
    return f"https://{settings.service_host}/important-followers?view=arrivals"


def _by_post(rows: list[dict]) -> dict[str, list[dict]]:
    """Group events by the post they were about, posts in order of first event."""
    groups: dict[str, list[dict]] = {}
    for row in rows:
        groups.setdefault(row.get("subject") or "", []).append(row)
    return groups


def _first_line(digest: Digest, uri: str) -> str | None:
    lines = (digest.previews.get(uri) or "").strip().splitlines()
    return lines[0][:160] if lines else None


def render_text(digest: Digest, limit: int = 25) -> str:
    out: list[str] = []
    counts = digest.counts

    if digest.problems:
        out.append("NEEDS ATTENTION")
        out += [f"  - {p}" for p in digest.problems]
        out.append("")

    reported = counts.get("reported")
    tracked = counts.get("tracked", 0)
    out.append(
        f"{tracked:,} followers tracked"
        + (f" ({reported:,} reported by Bluesky — the gap is permanent)" if reported else "")
    )
    out.append(
        f"{counts.get('verified', 0):,} verified · "
        f"{counts.get('mutuals', 0):,} mutuals · "
        f"{counts.get('ignored', 0):,} hidden"
    )
    if digest.last_sync_hours is not None:
        out.append(f"Last successful sweep {digest.last_sync_hours:.1f}h ago.")
    out.append("")

    def section(title: str, rows: list[dict]) -> None:
        if not rows:
            return
        out.append(f"{title} ({len(rows)})")
        for person in rows[:limit]:
            out.append(f"  {_line(person)}")
        if len(rows) > limit:
            out.append(f"  … and {len(rows) - limit} more")
        out.append("")

    section("NEW FOLLOWERS", digest.arrivals)
    section("RETURNED", digest.returns)
    if digest.has_important_arrivals:
        out.append(f"Recent important arrivals · {_important_arrivals_url()}")
        out.append("")

    if digest.renames:
        out.append(f"CHANGED HANDLE ({len(digest.renames)})")
        for person in digest.renames[:limit]:
            out.append(f"  {person.get('detail') or _line(person)}")
        out.append("")

    if digest.notable_interactions:
        out.append(f"{NOTABLE_TITLE} ({len(digest.notable_interactions)})")
        for uri, events in _by_post(digest.notable_interactions).items():
            first = _first_line(digest, uri)
            out.append(f"  “{first}”" if first else "  A post of yours")
            out.append(f"    {post_link(uri)}")
            out += [f"  {describe_interaction(r)[0]}" for r in events]
        out.append("")

    if not digest.has_follower_news:
        out.append("No follower changes in the last 24 hours.")
        out.append("")

    out.append(f"https://{settings.service_host}/")
    return "\n".join(out)


def _digest_fact(person: dict) -> str:
    """The one line under a name: how big, how relevant, and why verified."""
    if reason := person.get("standing_reason"):
        return reason
    bits = []
    followers = person.get("followers_count")
    if followers is not None:
        bits.append(f"{followers:,} followers")
    score = person.get("influence_score")
    if score is not None:
        bits.append(f"score {score:.0f}")
    if person.get("trusted_verifier_status") == "valid":
        bits.append("a trusted verifier")
    return " · ".join(bits) or "followed you"


def _section(title: str, people: list[dict], images: dict[str, bytes],
             limit: int) -> list[str]:
    if not people:
        return []
    out = [f'<tr><td style="padding:6px 2px 8px;">{h.kicker(f"{title} ({len(people)})")}</td></tr>']
    out.append(f'<tr><td><table role="presentation" width="100%" cellpadding="0" '
               f'cellspacing="0" border="0" style="background:{h.CARD};border:1px solid '
               f'{h.RULE};border-radius:8px;margin:0 0 14px;">')
    for person in people[:limit]:
        out.append(h.person_row(person, images, fact=_digest_fact(person), compact=True))
    if len(people) > limit:
        out.append(f'<tr><td colspan="2" style="padding:10px 14px 14px;'
                   f'font:12px/1.5 {h.SANS};color:{h.MUTED};">'
                   f"… and {len(people) - limit} more</td></tr>")
    out.append("</table></td></tr>")
    return out


def _totals(counts: dict) -> str:
    reported = counts.get("reported")
    gap = (f'<div style="font:11px/1.5 {h.SANS};color:{h.FAINT};padding-top:4px;">'
           f"{reported:,} reported by Bluesky — the gap is permanent</div>"
           if reported else "")
    return (f'<tr><td style="padding:0 0 14px;">'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            f'border="0" style="background:{h.CARD};border:1px solid {h.RULE};'
            f'border-radius:8px;"><tr><td style="padding:12px 14px;">'
            f'<div style="font:13px/1.6 {h.SANS};color:{h.INK};">'
            f"{counts.get('verified', 0):,} verified · "
            f"{counts.get('mutuals', 0):,} mutuals · "
            f"{counts.get('ignored', 0):,} hidden</div>{gap}"
            f"</td></tr></table></td></tr>")


def render_html(digest: Digest, limit: int = 25,
                images: dict[str, bytes] | None = None) -> str:
    """The digest as designed HTML: the alert family, at a day's scale.

    Compact rows rather than the alert's fuller ones: this email can list
    seventy-five people and still has to fit under Gmail's 102 KB clip.
    """
    images = images or {}
    counts = digest.counts

    when = (f"last successful sweep {digest.last_sync_hours:.1f}h ago"
            if digest.last_sync_hours is not None
            else "no successful sweep yet")
    out = [h.page("sonde: the last 24 hours")]
    out.append(h.headline(
        "The last 24 hours",
        f"{counts.get('tracked', 0):,} followers tracked · {when}",
    ))
    if digest.problems:
        out += h.callout("NEEDS ATTENTION", digest.problems)
    out.append(_totals(counts))

    out += _section("NEW FOLLOWERS", digest.arrivals, images, limit)
    out += _section("RETURNED", digest.returns, images, limit)
    if digest.has_important_arrivals:
        out.append(f'<tr><td style="padding:0 2px 14px;font:13px/1.6 {h.SANS};">'
                   f'<a href="{escape(_important_arrivals_url())}">Recent important arrivals</a>'
                   f'</td></tr>')
    out += _section("CHANGED HANDLE", digest.renames, images, limit)

    if digest.notable_interactions:
        out.append(f'<tr><td style="padding:6px 2px 8px;">'
                   f'{h.kicker(f"{NOTABLE_TITLE} ({len(digest.notable_interactions)})")}'
                   f"</td></tr>")
        out += h.cards(digest.notable_interactions, digest.previews, images,
                       compact=True, time=False)

    if not digest.has_follower_news:
        out.append(f'<tr><td style="padding:0 2px 10px;font:13px/1.6 {h.SANS};'
                   f'color:{h.MUTED};">No follower changes in the last 24 hours.</td></tr>')

    out.append(h.close(f"https://{settings.service_host}/"))
    return "\n".join(out)


def build_message(digest: Digest,
                  images: dict[str, bytes] | None = None) -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = digest.subject
    message["From"] = settings.smtp_username
    message["To"] = settings.notify_to
    # The plain part first and unchanged; the HTML is the alternative.
    message.set_content(render_text(digest))
    h.attach(message, render_html(digest, images=images), images or {})
    return message


async def send(digest: Digest) -> bool:
    """Returns True if an email actually went out."""
    if not settings.smtp_configured:
        log.info("digest not sent — SMTP is not configured")
        return False
    try:
        images = await avatars(digest.arrivals + digest.returns
                               + digest.notable_interactions)
    except Exception:  # noqa: BLE001 - a picture is never worth the email
        log.exception("avatar fetch failed; sending the digest with initials")
        images = {}
    await smtp.send(build_message(digest, images))
    return True


async def run_digest(force: bool = False) -> dict:
    run_id = await store.start_run("digest")
    try:
        digest = await gather()
        should = force or digest.worth_sending
        sent = await send(digest) if should else False
        if should and not sent:
            log.warning("digest had content but SMTP is not configured")
        await store.finish_run(
            run_id, status="ok", completed=1,
            actors_seen=len(digest.arrivals) + len(digest.departures),
        )
        await store.commit()
    except Exception as exc:  # noqa: BLE001
        await store.finish_run(run_id, status="failed", error=str(exc))
        log.exception("digest failed")
        raise
    return {
        "status": "ok", "kind": "digest", "sent": sent,
        "arrivals": len(digest.arrivals), "departures": len(digest.departures),
        "problems": len(digest.problems),
        "skipped": None if should else "nothing to report",
    }
