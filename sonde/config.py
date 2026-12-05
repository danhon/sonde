"""Settings, loaded from the environment (.env in local dev, compose env_file in prod)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from sonde import installation

load_dotenv()


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    @property
    def actor(self) -> str:
        account = installation.current().account
        return account.did if account else installation.environment_actor()

    @property
    def actor_label(self) -> str:
        account = installation.current().account
        return account.handle if account else self.actor

    # API
    api_base: str = field(
        default_factory=lambda: os.environ.get("BLUESKY_API_BASE", "https://public.api.bsky.app")
    )
    # The 3000 req/5min cap is per IP and shared house-wide with BlueBirdNET and
    # atproto-labeler, so we deliberately sit well under it.
    rate_limit_per_second: float = field(
        default_factory=lambda: _float("API_RATE_LIMIT_PER_SECOND", 3.0)
    )
    http_timeout_seconds: float = field(default_factory=lambda: _float("HTTP_TIMEOUT_SECONDS", 30.0))
    max_retries: int = field(default_factory=lambda: _int("HTTP_MAX_RETRIES", 4))

    # Cadence
    head_sweep_minutes: int = field(default_factory=lambda: _int("HEAD_SWEEP_MINUTES", 15))
    # Hard ceiling on the head sweep. It normally stops after 1 page, but on an
    # empty database — or if the known-DID set is ever wrong — every page looks
    # new and it would walk all 115. At a 15-minute cadence that is ~11k calls a
    # day on a shared IP. The full sweep picks up whatever the cap leaves.
    head_sweep_max_pages: int = field(default_factory=lambda: _int("HEAD_SWEEP_MAX_PAGES", 10))
    # The same guard for getFollows (BUG-15): a cursor that never stops would
    # otherwise walk forever against the shared IP budget. 1,000 pages is 100k
    # follows, far above any list sonde reads (affinity sources stop at
    # AFFINITY_MAX_FOLLOWS). Reaching it RAISES rather than truncating: a
    # short list handed to replace_my_follows would lose follow_uri for
    # everyone past the cap, and those can never be recovered.
    follows_max_pages: int = field(default_factory=lambda: _int("FOLLOWS_MAX_PAGES", 1000))
    full_sweep_hours: int = field(default_factory=lambda: _int("FULL_SWEEP_HOURS", 6))
    profile_ttl_days: int = field(default_factory=lambda: _int("PROFILE_TTL_DAYS", 7))

    # Affinity index. Sources come from a BAND of follow-list sizes: below the
    # floor a source endorses almost nobody (a pilot measured 0.8% coverage from
    # 200 such sources), above the ceiling the endorsement is diluted and the
    # list is expensive. Measured cost is ~7.2 calls per source.
    affinity_min_follows: int = field(default_factory=lambda: _int("AFFINITY_MIN_FOLLOWS", 150))
    affinity_max_follows: int = field(default_factory=lambda: _int("AFFINITY_MAX_FOLLOWS", 2000))
    affinity_max_sources: int = field(default_factory=lambda: _int("AFFINITY_MAX_SOURCES", 600))

    # Recent posts. getAuthorFeed is 1 call per actor with no bulk equivalent,
    # so fetching all 10,042 every run would be 40k calls/day on a shared IP.
    # Automatic post fetching covers the top N by influence plus every verified
    # follower. Everyone else is fetched on demand from their own page.
    posts_top_n: int = field(default_factory=lambda: _int("POSTS_TOP_N", 500))
    posts_per_run: int = field(default_factory=lambda: _int("POSTS_PER_RUN", 800))
    posts_ttl_hours: int = field(default_factory=lambda: _int("POSTS_TTL_HOURS", 20))

    # Interaction capture. listNotifications is ~190x cheaper than walking my
    # own posts, so the cap is generous; incremental runs stop early anyway.
    interaction_max_pages: int = field(
        default_factory=lambda: _int("INTERACTION_MAX_PAGES", 250))

    # The light notifications check that runs after each head sweep. About
    # 480 likes and reposts arrive a day, so 15 minutes is a page or two; the
    # cap only matters after an outage, when the 6-hourly sync is the backstop.
    notification_check_max_pages: int = field(
        default_factory=lambda: _int("NOTIFICATION_CHECK_MAX_PAGES", 5))
    # How old a like or repost author's follower count may be before the check
    # asks getProfiles again. Crossing the large-account line is slow.
    follower_count_max_age_days: int = field(
        default_factory=lambda: _int("FOLLOWER_COUNT_MAX_AGE_DAYS", 7))

    # Exact relevance (getKnownFollowers) — auth only, 1+ calls per actor.
    relevance_top_n: int = field(default_factory=lambda: _int("RELEVANCE_TOP_N", 1000))

    # Curated moderation lists applied as a first-pass filter. Each list can
    # still be switched off individually in the UI.
    moderation_curators: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            h.strip() for h in
            os.environ.get("MODERATION_CURATORS", "skywatch.blue").split(",")
            if h.strip()
        )
    )
    moderation_enabled: bool = field(
        default_factory=lambda: _bool("MODERATION_ENABLED", True)
    )

    # Safety rails on departure detection
    departure_confirm_sweeps: int = field(
        default_factory=lambda: _int("DEPARTURE_CONFIRM_SWEEPS", 2)
    )
    mass_departure_pct: float = field(default_factory=lambda: _float("MASS_DEPARTURE_PCT", 2.0))

    # The same rail on the other list. Looser than departures on purpose: the
    # follow list is small enough that unfollowing a handful of people is a
    # normal afternoon, where losing 2% of ~10k followers never is. This is
    # sized to catch a sweep that returns nothing or nearly nothing, which is
    # the failure that actually happened, not to police ordinary unfollowing.
    mass_unfollow_pct: float = field(default_factory=lambda: _float("MASS_UNFOLLOW_PCT", 25.0))

    # Display policy for followers who turned off logged-out visibility
    # Following is the one thing sonde writes to Bluesky. On by default because
    # it was asked for and is useless off, but it is a single switch: set
    # ENABLE_FOLLOW_WRITE=false and the buttons disappear and the route refuses.
    enable_follow_write: bool = field(
        default_factory=lambda: _bool("ENABLE_FOLLOW_WRITE", True)
    )
    respect_no_unauthenticated: bool = field(
        default_factory=lambda: _bool("RESPECT_NO_UNAUTHENTICATED", False)
    )

    # Storage
    db_path: str = field(default_factory=lambda: os.environ.get("DB_PATH", "./sonde.db"))
    backup_dir: str = field(default_factory=lambda: os.environ.get("BACKUP_DIR", "./sonde-backups"))
    backup_keep: int = field(default_factory=lambda: _int("BACKUP_KEEP", 14))

    # Email digest, sent once a day in local time. The timezone matters: a
    # cron job pinned to UTC would drift an hour with daylight saving.
    digest_hour: int = field(default_factory=lambda: _int("DIGEST_HOUR", 14))
    digest_minute: int = field(default_factory=lambda: _int("DIGEST_MINUTE", 0))
    digest_timezone: str = field(
        default_factory=lambda: os.environ.get("TZ", "America/Los_Angeles")
    )
    @property
    def smtp_host(self) -> str:
        email = installation.browser_email()
        return email.host if email else os.getenv("SMTP_HOST", "")

    @property
    def smtp_port(self) -> int:
        email = installation.browser_email()
        return email.port if email else _int("SMTP_PORT", 465)

    @property
    def smtp_username(self) -> str:
        email = installation.browser_email()
        return email.username if email else os.getenv("SMTP_USERNAME", "")

    @property
    def notify_to(self) -> str:
        email = installation.browser_email()
        return email.recipient if email else os.getenv("NOTIFY_TO", "")

    # Verified arrivals, emailed as they happen rather than waiting for the
    # daily digest. Detection is free — `verification` rides along in the same
    # getFollowers payload the sweep already fetches — so the only cost is the
    # email itself, and the only real risk is sending too many of them.
    enable_verified_alerts: bool = field(
        default_factory=lambda: _bool("ENABLE_VERIFIED_ALERTS", True)
    )
    # Bounds a backlog. If the app is down for a week, coming back up should
    # report the last two days of verified arrivals, not all of them at once —
    # the digest and /changes are where the full record lives.
    verified_alert_lookback_hours: int = field(
        default_factory=lambda: _int("VERIFIED_ALERT_LOOKBACK_HOURS", 48)
    )
    # How many are named in the email before it says "and N more".
    verified_alert_max_listed: int = field(
        default_factory=lambda: _int("VERIFIED_ALERT_MAX_LISTED", 12)
    )
    # At most one alert email this often, both kinds together. The head sweep
    # keeps running every 15 minutes; this is how often it may turn into mail.
    alert_interval_minutes: int = field(
        default_factory=lambda: _int("ALERT_INTERVAL_MINUTES", 30)
    )
    verified_alert_to: str = field(
        default_factory=lambda: os.environ.get("VERIFIED_ALERT_TO", "")
    )
    # Notable likes and reposts of the operator's posts, emailed after each
    # head sweep (sonde#11). Off until switched on: deploying must not start
    # emailing. Sent to the same address as arrival alerts.
    enable_interaction_alerts: bool = field(
        default_factory=lambda: _bool("ENABLE_INTERACTION_ALERTS", False)
    )
    # Older than this is left to the digest rather than emailed late.
    interaction_alert_lookback_hours: int = field(
        default_factory=lambda: _int("INTERACTION_ALERT_LOOKBACK_HOURS", 48)
    )
    # A large account has strictly more followers than this, and counts as
    # notable even unverified (GLOSSARY.md). 10,000 is from sonde#10: in the
    # 30 days measured, accounts above it were 70% of notable likes and reposts.
    large_account_followers: int = field(
        default_factory=lambda: _int("LARGE_ACCOUNT_FOLLOWERS", 10_000)
    )

    # Web
    web_host: str = field(default_factory=lambda: os.environ.get("WEB_HOST", "127.0.0.1"))
    web_port: int = field(default_factory=lambda: _int("WEB_PORT", 8090))

    # Build stamp, injected by the Dockerfile
    build_sha: str = field(default_factory=lambda: os.environ.get("BUILD_SHA", "dev"))
    build_time: str = field(default_factory=lambda: os.environ.get("BUILD_TIME", ""))

    # Comparing what is deployed against the default branch needs to ask GitHub,
    # and the repository is private, so it needs a credential. Without one the
    # build panel still shows what is running — it just cannot say whether that
    # is current. A fine-grained token with read-only Contents on this one repo
    # is enough; nothing here writes.
    github_repo: str = field(
        default_factory=lambda: os.environ.get("GITHUB_REPO", "danhon/sonde"))
    github_branch: str = field(
        default_factory=lambda: os.environ.get("GITHUB_BRANCH", "main"))

    @property
    def can_check_for_updates(self) -> bool:
        return bool(os.getenv("GITHUB_TOKEN") and self.github_repo)

    @property
    def smtp_configured(self) -> bool:
        return bool(self.smtp_host and self.smtp_username and self.notify_to)

    @property
    def alert_to(self) -> str:
        """Alerts can go somewhere else — a phone that pings, say — but default
        to wherever the digest goes."""
        return self.verified_alert_to or self.notify_to

    @property
    def verified_alerts_configured(self) -> bool:
        return bool(
            self.enable_verified_alerts
            and self.smtp_host and self.smtp_username and self.alert_to
        )

    @property
    def interaction_alerts_configured(self) -> bool:
        return bool(
            self.enable_interaction_alerts
            and self.smtp_host and self.smtp_username and self.alert_to
        )

    @property
    def service_host(self) -> str:
        return os.environ.get("SERVICE_HOST", "localhost:8090")

    @property
    def page_size(self) -> int:
        """getFollowers / getFollows max. Pages come back short; that is not an end signal."""
        return 100

    @property
    def profiles_batch(self) -> int:
        """actor.getProfiles hard maximum."""
        return 25

    def db_file(self) -> Path:
        return Path(self.db_path)


settings = Settings()
