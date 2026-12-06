# sonde

A follower tracker for [Bluesky](https://bsky.app). Sweeps who follows
any selected public Bluesky account, tracks arrivals and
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
| [Style guide](docs/style-guide.md) · [Pattern library](docs/pattern-library.md) | Interface standards and reusable templates |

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
| `/` | Dashboard with important followers, reputation, audience composition, growth, and recent sweeps |
| `/important-followers` | Find followers with public standing, see why they surfaced, and browse recent important arrivals or people in confirmed circles |
| `/reputation` | Compare important arrivals and repeat responders across two 30-day windows, with evidence and collection coverage |
| `/audience-composition` | See occupations, current institutions, and confirmed circles across visible followers, with a comparison of recent and longer-standing followers |
| `/followers` | Full table — sort by influence / follower count / recency / handle; filter by verified, mutual, private, minimum followers, free text |
| `/followers/{did}` | Detail: profile, score breakdown, verification records, full event history |
| `/influential` | Leaderboard — **by reach** or **by relevance to you** — each row decomposed |
| `/verified` | The 147, grouped by issuing verifier |
| `/changes` | Arrival/departure timeline |
| `/post-responses` | Rank your posts, see captured response trends, and open a post to filter and sort its responders |
| `/api/status` | First follower import state, live job progress, next scheduled runs and last-sync age (polled by the nav strip) |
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

`--schedule` starts the first full sweep automatically. For a manual run with
the scheduler off, use `--once` to import the starting follower list. A head
sweep needs that baseline before it can look for new followers.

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

Open **Bot reports** in the top navigation to see each enrolled Bluesky
account's interactions and posts over time. Select a day, interaction kind, or
post to see the underlying activity. The comparison uses the median number of
responses in a post's first 24 hours, using completed windows with coverage.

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

Browser setup handles the account selection and optional connections. For
deployment settings, copy `.env.example` to `.env` and fill in the settings
you need. **Never commit `.env`.**

```env
# The hostname sonde's emails link to
SERVICE_HOST=sonde.example.com

# Leave blank for browser setup. Existing environment-managed installations
# keep the original Bluesky handle (without @) or DID here.
BLUESKY_ACTOR=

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

# Optional app password for notifications, exact affinity and follow-back.
# Use an app password from bsky.app/settings/app-passwords.
BLUESKY_APP_PASSWORD=
ENABLE_TIER3=false
TIER3_TOP_N=500

# API access for other programs. Comma-separated name:secret[:write] entries;
# empty (the default) switches the API off entirely. A token is read-only
# unless its entry says `write`. See API.md.
#   python -c "import secrets; print(secrets.token_urlsafe(32))"
SONDE_API_TOKENS=

# Email. Leave these blank to manage delivery in the browser.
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

Sonde is MIT-licensed ([LICENSE](LICENSE)). Install Git and Docker with
Compose v2.24 or newer.

Choose a release tag or full commit SHA. The commands below pin the current
checkout and print its full SHA so you can use it again on another machine.

```bash
git clone https://github.com/danhon/sonde.git
cd sonde
SONDE_REVISION=$(git rev-parse HEAD)  # or set this to a release tag or full commit SHA
git switch --detach "$SONDE_REVISION"
git rev-parse HEAD
docker compose -p sonde-local up --build
```

Open [Sonde on this machine](http://127.0.0.1:8090). Copy the **Sonde setup
code** from your container console, enter it alongside a Bluesky handle or
DID, and check the resolved account before selecting **Confirm and import**.
The code expires after 30 minutes and can claim the installation once. The
import starts automatically and shows pages fetched and followers seen. If
the import fails, check the message on the page and select **Retry import**.
When Sonde says the reports are ready, select **Open dashboard**. Docker's
`healthy` status means the web server responds, including during setup and
import. A successful import can have zero followers.

If the code expires, restart the unclaimed container to see a fresh one in
its startup output. An operator with a private Docker terminal can also
replace the code with `docker compose -p sonde-local exec -T app sonde --setup-code`.

For more detail on a failed import, check the container logs.

```bash
docker compose -p sonde-local logs --tail=100 app
```

Direct Compose runs store backups and logs in named volumes by default. On
an existing direct Compose deployment that reads `./backups` or `./logs`, set
`BACKUP_HOST_DIR=./backups` and `SONDE_LOG_DIR=./logs` to keep those host mounts.
`make run` supplies those values and prepares the folders for UID 10001 using
`setfacl` on Linux.

### Optional connections

Open **Settings → Manage Bluesky and email connections** to add, replace or
remove a Bluesky app password or SMTP connection. Generate a dedicated app
password in Bluesky. Sonde uses it on the next authenticated sync for the
selected account. Browser app-password connections use `bsky.social`.

For email, supply the SMTP host and port, the sender email used as the SMTP
username, the recipient, and the provider's SMTP password. Use port 465 for
implicit TLS or your provider's STARTTLS port. Sonde uses the deployment's
`SERVICE_HOST` as the destination hostname for links in emails. Set it to
the hostname of your authenticated HTTPS deployment if recipients need to
open those links remotely.

Passwords are saved in the private installation database beside the report
database on the data volume. They are omitted from the browser, application
logs, and nightly report snapshots. Restrict access to the data volume and
any backups of it. Treat the private installation database as a credential.

### Configuration precedence and reset

An existing installation with `BLUESKY_ACTOR` set can keep using that
environment configuration. If a populated report volume predates browser
setup, keep its original `BLUESKY_ACTOR` for Sonde to open the reports.

After a browser claim, the saved account DID owns that volume. Changing
`BLUESKY_ACTOR` cannot change the account. A password supplied in the
environment takes precedence only when `BLUESKY_ACTOR` also identifies this
account by the saved handle or DID. SMTP environment configuration takes
precedence as a group if any of `SMTP_HOST`, `SMTP_USERNAME`, `SMTP_PASSWORD`,
or `NOTIFY_TO` is set. Edit environment-managed connections in the deployment
and recreate the container to apply them.

To start over or track a different account, stop the existing Sonde and
deploy with a new empty data volume. For local Compose, use a different
project name with `docker compose -p sonde-next up --build` and leave
`BLUESKY_ACTOR` empty. The old volume remains available under its original
project name.

### Stop and restart

Press Ctrl+C in the terminal running Sonde, or stop it from another terminal
in the checkout. Start it again with `up` or start the existing container in
the background with `start`. Use `up` after editing `.env` to apply the new
settings. The named data volume retains setup and follower data across
container replacement. An interrupted first import restarts automatically.

```bash
docker compose -p sonde-local stop app
docker compose -p sonde-local start app
```

### Test backup recovery

After the first full sweep succeeds, create a snapshot and note the filename
printed by `sonde --backup`. Copy that file out of the container's backup
volume.

```bash
docker compose -p sonde-local exec app sonde --backup
mkdir -p backups
docker compose -p sonde-local cp app:/backup/sonde-YYYY-MM-DD.db ./backups/
```

Substitute the printed filename for `sonde-YYYY-MM-DD.db` and use the same
handle or DID as the original installation. A report-only snapshot omits
the installation database, so the restore needs the original `BLUESKY_ACTOR`
or its matching private installation database. This recovery test uses
`BLUESKY_ACTOR` and runs with its own report database and the scheduler off.

```bash
docker run --rm --publish 127.0.0.1:8091:8090 \
  --mount "type=bind,source=$PWD/backups,target=/restore,readonly" \
  --env BLUESKY_ACTOR=your-handle.bsky.social \
  --env DB_PATH=/tmp/sonde-restore.db --env ENABLE_FOLLOW_WRITE=false \
  sonde-local-app sh -c 'cp "/restore/$1" "$DB_PATH" && exec sonde' sh sonde-YYYY-MM-DD.db
```

Open [the restored follower list](http://127.0.0.1:8091/followers) and check the
tracked account and a few follower rows against the running install. Press
Ctrl+C to remove the temporary container.

### Remote access

The local setup publishes Sonde only on `127.0.0.1:8090`. Before making it
accessible remotely, require sign-in at an HTTPS reverse proxy for all web UI
routes, including `/setup`, `/settings/connections` and `/api/status`. Keep the
backend port reachable only from the proxy. Sonde relies on the proxy for
sign-in. Forward the original `Host` and `X-Forwarded-Proto` headers, and set
`FORWARDED_ALLOW_IPS` in the Sonde deployment to that proxy's address or private
network so Sonde recognizes the HTTPS request.

For a hosted rollout, open the service's private live log or deployment
console in your hosting dashboard and copy the latest **Sonde setup code**.
Complete the claim in the browser after signing in to your HTTPS Sonde URL.
Restrict access to container logs while setup is available. To refresh an
expired code, use the hosting dashboard's restart or private terminal.

Leave `SONDE_API_TOKENS` unset or empty and block `/api/v1` at the proxy unless
a machine client needs it. For a machine client, configure a bearer token and
limit the proxy's sign-in bypass to `/api/v1` and its subpaths. See [API.md](API.md).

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

**The daily digest** (14:00 local) reports arrivals, returns, renames, notable
likes and reposts of your posts (grouped by post, alerted or not), and anything unhealthy,
including any alert of either kind given up on. A quiet day
sends nothing; a broken day always sends.
Important arrivals and returns lead their lists with the reason they surfaced
and a link to the dashboard's recent important arrivals.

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
