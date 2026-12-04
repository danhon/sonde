# sonde

A follower tracker for [Bluesky](https://bsky.app). Sweeps who follows
[@danhon.com](https://bsky.app/profile/danhon.com), tracks arrivals and
departures over time, shows which followers are **verified**, and ranks which
ones are **influential** — with a score it can explain.

> **Status: in production** for its author, behind a sign-in. All three
> goals are answered, plus mutuals, circles, institutions, interaction
> leaderboards, follow-back, five visualisations, a nightly snapshot, instant
> verified-follower alerts and a read-mostly JSON API for other programs.
> 942 tests pass; the browser eval checks 226 page renders across two engines
> and seven viewports.

This README is for running sonde. The reasoning behind it lives
elsewhere:

| | |
|---|---|
| [PLAN.md](PLAN.md) | The design — what was measured and what follows from it |
| [HISTORY.md](HISTORY.md) | What was built, in order, and why |
| [BUGS.md](BUGS.md) | What is currently wrong |
| [SCORING.md](SCORING.md) | How the influence score is calculated |
| [API.md](API.md) | The HTTP/JSON API other programs read sonde through |

---
## What it does

- **Spots new followers within 15 minutes** for about two API calls, because the follower list is ordered newest-first
- **Sweeps the whole list** every 6 hours — 115 requests, ~39 seconds — to catch departures, which can only be proven by absence
- **Shows verified followers** — currently 147 — with who verified them and when. This data rides along with the follower list at no extra API cost
- **Ranks influential followers** on an explainable 0–100 score built from reach, relevance, selectivity, output, and verification. Every row shows exactly what produced its number
- **Emails you when a verified account follows** — within one head sweep, about 15 minutes, and for no extra API calls. A daily digest covers everything else
- **Tracks change over time** — arrivals, departures, returns, handle changes, and a daily growth chart, with guards so a failed sync can never masquerade as a mass unfollow
- **Flags mutuals** by cross-referencing your own follow list
- **Needs no credentials.** Everything above runs unauthenticated. An app password is optional and only unlocks the extras (exact affinity, interactions, follow-back, follow dates)
## Why "sonde"

A sonde is an instrument you send up into something you can't observe directly,
to take measurements and radio them back. Same idea.
## Web UI

**FastAPI** + **Jinja2** + **Tailwind CSS** (compiled and committed, `make css`), server-rendered. It has no
login of its own: run it behind one (Running it yourself).

| Route | Description |
|---|---|
| `/` | Dashboard: tracked vs reported totals, verified, mutuals, growth chart, recent arrivals/departures, top 10 influential, last sync |
| `/followers` | Full table — sort by influence / follower count / recency / handle; filter by verified, mutual, private, minimum followers, free text |
| `/followers/{did}` | Detail: profile, score breakdown, verification records, full event history |
| `/influential` | Leaderboard — **by reach** or **by relevance to you** — each row decomposed |
| `/verified` | The 147, grouped by issuing verifier |
| `/changes` | Arrival/departure timeline |
| `/post-responses` | Rank your posts, see captured response trends, and open a post to filter and sort its responders |
| `/api/status` | Live job progress, next scheduled runs, last-sync age (polled by the nav strip) |
| `/api/v1/*` | Machine-readable JSON for other programs — token, not Authelia. See [API.md](API.md) |
| `/healthz` | Unauthenticated liveness probe — also reports running jobs and scheduler state |

Every page carries a live activity strip showing what is running, how far
through it is, and when the next job is due — polling every 3s while a job runs
and every 15s when idle.

### Post responses

Open **Post responses** in Sonde’s navigation. Pick a response window and rank
posts by distinct people, captured responses, direct replies, or latest
response. Sonde counts responses by when it observed them through Bluesky
notifications. Distinct people are counted once across the selected window.
Open a post to see how people responded and filter by response type or current
follower status.

The trend shows captured likes, reposts, direct replies, and quotes. The chart
marks dates with incomplete or unknown notification scan coverage. Use **Browse
historical replies** to see posts named by older notifications that lack a
captured immediate parent. Those replies have their own counts apart from the
response totals and responder list.

Select **Load post text for this page** to look up text for up to 25 displayed
posts. Post details offer a lookup for that post. Sonde reuses the local preview
cache and links to Bluesky even when the text is unavailable. A Bluesky app
password is needed to collect new notifications.

### Review the prototypes

Start a local review with a Sonde backup that has already collected followers,
interactions, and affinity data.

```bash
./scripts/review-prototypes /path/to/sonde-backup.db
```

Open `http://127.0.0.1:8091/prototypes`. The review runs from a disposable
copy. Saved segments and follow-up decisions are kept in that copy while the
server is running. The review server has scheduling and follow writes disabled.

## Running

```bash
uv run sonde                  # web UI only
uv run sonde --once           # one full sweep (115 calls, ~38s) and exit
uv run sonde --head           # one head sweep (1–2 calls) and exit
uv run sonde --hydrate        # fill in follower counts; --limit N to cap
uv run sonde --rescore        # recompute every influence score
uv run sonde --backup         # daily rollup + snapshot
uv run sonde --alerts         # email any verified arrivals not yet alerted
uv run sonde --schedule       # web UI + scheduler (production mode)
```

A cold start needs `--once` before anything else: the head sweep deliberately
no-ops without a baseline, since with nothing known every page looks new and it
would walk all 115 pages every 15 minutes.

Logs go to stdout as text, and to `app.log` in the log folder as JSON
lines. A request's line carries its
path only, never the query string or a token (LOG-2); `/healthz` and
`/api/status` only when they fail. The container runs as uid 10001, which
must be able to write to the log and snapshot folders. Docker's healthcheck is
`sonde/healthcheck.py`, on `/healthz`.

## Local development

```bash
# Install uv if needed
curl -LsSf https://astral.sh/uv/install.sh | sh

uv sync
cp .env.example .env
$EDITOR .env

uv run pytest
```

The stylesheet, `sonde/web/static/app.css`, is compiled from the templates by
Tailwind 3.4.17's standalone CLI and committed, so nothing else needs Node or
a build step. After adding or changing a class in a template, run `make css`
(it downloads the pinned CLI once and checks its SHA-256) and commit the
result; CI's `make css-check` fails when they disagree. Pages send a
`Content-Security-Policy` of `script-src 'self'`, so behaviour goes in
`sonde/web/static/sonde.js`, never in an inline `<script>` or `on…=`
attribute (`sonde/web/headers.py`).
## Bot analytics

Open `/bots` to see each enrolled Bluesky account's interactions and posts
over time. Select a day, interaction kind, or post to see the underlying
activity. The comparison uses the median number of responses in a post's
first 24 hours, using completed windows with coverage.

Enroll accounts in the host's `.env` using their stable Bluesky DIDs and a
dedicated app password for each account.

```dotenv
SONDE_BOT_ACCOUNTS='[{"did":"did:plc:yourbot","label":"Example Bot","password_env":"SONDE_BOT_EXAMPLE_APP_PASSWORD"}]'
SONDE_BOT_EXAMPLE_APP_PASSWORD=your-app-password
```

An entry can set `pds` to its HTTPS Personal Data Server URL when the
account is hosted outside `bsky.social`. Start Sonde with `--schedule` to
collect activity. Sonde imports available history, polls every 15 minutes,
and marks days with incomplete coverage. Removing an account from the list
pauses its collection and keeps the report history.

At 2 p.m. Pacific, Sonde sends one Bot digest for the previous Pacific
calendar day when an enrolled account received an interaction or had a
collection problem. It uses the existing SMTP settings.

## Configuration

Copy `.env.example` to `.env` and fill it in. **Never commit `.env`.**

```env
# The hostname sonde's emails link to
SERVICE_HOST=sonde.example.com

# Whose followers to track — handle or DID
BLUESKY_ACTOR=danhon.com

# Bluesky API
BLUESKY_API_BASE=https://public.api.bsky.app
API_RATE_LIMIT_PER_SECOND=3        # cap is 3000 req / 5 min / IP, shared house-wide
                                   # with BlueBirdNET and atproto-labeler — hence 3, not 5

# Sync cadence
HEAD_SWEEP_MINUTES=15              # cheap check for new followers (1–2 calls)
FULL_SWEEP_HOURS=6                 # whole list; also sets unfollow latency: 2 sweeps = 12h
PROFILE_TTL_DAYS=7                 # how often to re-fetch each follower's counts
FOLLOWER_COUNT_MAX_AGE_DAYS=7      # same, for anyone who likes or reposts (strangers too)
NOTIFICATION_CHECK_MAX_PAGES=5     # pages the 15-minute notifications check reads at most
LARGE_ACCOUNT_FOLLOWERS=10000      # more than this counts as notable, verified or not

# Display policy for followers who turned off logged-out visibility (1,838 of them).
# false = show them, marked "private". true = count them, withhold from tables/exports.
RESPECT_NO_UNAUTHENTICATED=false

# Optional — only for tier-3 enrichment and list writing. Leave blank to run fully
# unauthenticated. Use an app password from bsky.app/settings/app-passwords,
# never your account password.
BLUESKY_APP_PASSWORD=
ENABLE_TIER3=false
TIER3_TOP_N=500

# API access for other programs. Comma-separated name:secret[:write] entries;
# empty (the default) switches the API off entirely. A token is read-only
# unless its entry says `write`. See API.md.
#   python -c "import secrets; print(secrets.token_urlsafe(32))"
SONDE_API_TOKENS=

# Email. Blank SMTP_HOST means nothing is ever sent — see "Email" below.
SMTP_HOST=
SMTP_USERNAME=
SMTP_PASSWORD=
NOTIFY_TO=
ENABLE_VERIFIED_ALERTS=true        # instant email when a NOTABLE account follows
ALERT_INTERVAL_MINUTES=30          # at most one alert email this often, both kinds

# Database — set by Dockerfile default; only override if needed
# DB_PATH=/data/sonde.db
TZ=America/Los_Angeles
```
## Running it yourself

sonde is MIT-licensed ([LICENSE](LICENSE)). It needs Docker, and nothing else
of the setup it was built on:

```bash
git clone https://github.com/danhon/sonde.git && cd sonde
cp .env.example .env
$EDITOR .env          # BLUESKY_ACTOR at least: whose followers to track
make run              # docker compose up --build, on http://127.0.0.1:8090
docker compose exec app sonde --once   # the first full sweep, then it runs itself
```

`compose.yml` is the service: the image, `.env`, its data volume, and the
snapshot and log folders (`./backups`, `./logs` by default;
`BACKUP_HOST_DIR` and `SONDE_LOG_DIR` move them). `compose.override.yml`
publishes the port on 127.0.0.1 only, and docker compose reads it only when
`COMPOSE_FILE` isn't set.

**It has no login of its own.** Anyone who can reach the port can use it,
follow and unfollow included, so put it behind something that signs people in
before you expose it beyond your machine. The `/api/v1` paths are the
exception: they want a bearer token (`SONDE_API_TOKENS`, [API.md](API.md)),
and a proxy in front should let them through without the sign-in, but only
from where you trust.

The author's own deployment (its proxy routes, sign-in, limits and backups)
lives outside this repo.

## Evals

Unit tests prove the logic is self-consistent; the evals prove it agrees with
Bluesky. They make real API calls, so they're deliberately outside `pytest`.

```bash
uv run pytest                                   # 217 unit tests
uv run python -m evals.live_sweep               # full sweep vs measured baseline
uv run python -m evals.live_sweep --head        # head sweep cost
uv run python -m evals.verified_check           # issuer distribution
uv run python -m evals.score_check --limit 1500 # hydrate, then inspect the ranking
uv run python -m evals.affinity_check           # affinity + institution signal
```

The baselines are the 2026-07-26 measurements. A failure means either the API
changed or sonde did — both worth knowing.
## Email

Two kinds, both off unless `SMTP_HOST`, `SMTP_USERNAME` and `NOTIFY_TO` are set.

**The daily digest** (14:00 local) reports the day: arrivals ranked by
influence, departures, returns, renames, the day's notable likes and reposts
of your posts (grouped by post, alerted or not), and anything unhealthy,
including any alert of either kind given up on. A quiet day
sends nothing; a broken day always sends.

**Verified-arrival alerts** fire as they happen — one head sweep of latency,
about 15 minutes — when a verified account or a trusted verifier follows you.
Detection is free: `verification` is already in the follower list the sweep
fetched.

The awkward parts are all about not being annoying:

- **It never reports the past.** The first run with alerting actually on stamps
  a watermark at the end of the event log and alerts nothing before it, so
  neither deploying it nor switching it on months later opens with a week of
  backdated email. `VERIFIED_ALERT_LOOKBACK_HOURS` bounds the other side, so
  coming back from downtime doesn't dump a backlog.
- **It claims before it sends,** so a crash mid-send costs a missed alert rather
  than a duplicate one. That is the cheaper failure because the digest lists the
  same arrival anyway — and after three failed attempts it gives up and the
  digest says so, rather than retrying forever in silence.
- **A burst is one email.** Twelve notable arrivals in a sweep is one message
  naming twelve of them, and no more than one alert email goes out every
  `ALERT_INTERVAL_MINUTES` (30), whether arrivals or likes.
- **Hidden followers stay hidden.** Anything the moderation lists removed from
  the tables doesn't turn up in your inbox instead.

Both alert emails carry an HTML part with each person's avatar embedded in it
(no remote images: nothing loads when the email is opened, and Gmail's
102 KB clip is a test, not a hope). The plain-text part is the whole email it
has always been, because that is what a watch and a lock screen show. Run
`make email-preview` to look at both layouts with made-up people in them.

Set `ENABLE_VERIFIED_ALERTS=false` to turn them off, or `VERIFIED_ALERT_TO` to
send them somewhere other than the digest.

**Notable like and repost alerts** (`ENABLE_INTERACTION_ALERTS`, off by
default) email every like or repost of your posts by a notable account —
verified, a trusted verifier, or more than `LARGE_ACCOUNT_FOLLOWERS` — read
after every notifications check (every 15 minutes), and emailed at most once
every `ALERT_INTERVAL_MINUTES`. Same rules as
arrival alerts (watermark on first enabled run, claim before send, three
attempts, `INTERACTION_ALERT_LOOKBACK_HOURS`), plus: every event is listed,
grouped by post; the subject gives counts, never names; and nothing is sent
23:00–07:00 Pacific, when the night arrives as one email at 07:00. Same address
as arrival alerts. It never marks your Bluesky notifications as read.
## Snapshots

`follow_events` is the only data here that can't be re-fetched from Bluesky, so a
nightly `VACUUM INTO` writes a timestamped copy to `/backup`, keeping 14. It's a
consistent snapshot of the live database taken without stopping the app.

On the host the copies are in `BACKUP_HOST_DIR` (`./backups` by default). They
protect against a corrupt database, not a lost host: copy that folder off the
host to cover that. (The author's deployment does, nightly, since 2026-11-18,
reversing the on-box-only choice in PLAN.md §9.)
