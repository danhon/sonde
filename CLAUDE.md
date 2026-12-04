# sonde — operational notes for Claude

How the author's box runs it (routing, sign-in, deploys, backups) isn't in
this repo: on that box it is in `CLAUDE.local.md`, linked from the
deployment, which Claude Code loads beside this file.

Docs in this repo, split by what they answer:

| | |
|---|---|
| [README.md](README.md) | Running, configuring and deploying it |
| [PLAN.md](PLAN.md) | The design — what was measured, what follows from it, and the rules the code must obey |
| [HISTORY.md](HISTORY.md) | What was built, in order, and why. Where a threshold's justification lives |
| [ACCESS.md](ACCESS.md) | Who can see what — the public read-only view and the rules that keep it redacted |
| [BUGS.md](BUGS.md) | Reproduced defects, ranked. Delete an entry when it is fixed |
| [SCORING.md](SCORING.md) | The influence score in full |

All grounded in measurements against the live API from 2026-07-26 onward — if
you change a number, re-measure rather than re-estimate. Put new milestone
narrative in HISTORY.md, not PLAN.md: that is how PLAN.md reached 1,888 lines,
three quarters of which was changelog appended to a design document.

## Non-obvious things that will bite

These were all found by probing the live API. Tests exist for each; if a test
here starts failing, suspect the API changed rather than the test.

1. **The cursor is the only end-of-list signal.** `getFollowers` pages come back
   short — mean 87.3 of a requested 100, only 5 of 115 pages full — because the
   AppView drops unservable accounts *after* selecting 100 records. Stopping on
   `len(page) < limit` ends the sweep on page 1.
2. **`getProfiles` silently omits actors it can't resolve** — HTTP 200, shorter
   array, no error. Always map results back by DID. Index-zipping assigns
   follower counts to the wrong people with no error anywhere.
3. **`followersCount` will never equal the number of enumerable followers.**
   11,451 vs 10,041 as measured. That gap is permanent, not a bug.
4. **`verification` is omitted entirely for unverified accounts** — it is not
   set to `"none"`. Parse defensively.
5. **The follower list is newest-follow-first.** This is what makes the head
   sweep possible; if it ever stops being true, arrivals will be missed silently.
6. **Only a complete full sweep may mark departures.** Head sweeps must never
   compute them — they deliberately don't see most of the list.

## Following is the one thing sonde writes

Everything else reads. `/followers/{did}/follow` creates a real, public follow
record on the operator's account, so it is guarded: follow-back only (the
subject must be a current, non-hidden follower), never retried on failure, the
record URI is stored so the same control undoes it, and every attempt — success
or failure — lands in `follow_events`.

`replace_my_follows` deletes and reinserts wholesale. It must keep carrying
`follow_uri` across: `getFollows` returns subjects, not record keys, so a lost
URI can never be recovered and that follow becomes impossible to undo from
sonde.

Turn it all off with `ENABLE_FOLLOW_WRITE=false`.

## Every write must come from sonde's own pages

A middleware refuses any non-GET request whose `Sec-Fetch-Site` is not
`same-origin`/`none`, falling back to an `Origin`-against-`Host` comparison. The
line that matters refuses **`same-site`**: the Authelia cookie is scoped to
`domain: sgc.rayandhon.com` with the default `same_site: lax`, so every sibling
service on ubuntuplex is same-site and could otherwise POST here with the
operator's session attached.

Consequences for anything added later: a new POST route is covered automatically
and needs no decorator, but **an endpoint meant to be called from another origin
will 403** and no amount of route-level code will change that — the middleware
runs in front of the router. Requests with neither header (curl, the test suite)
are allowed by design, which is why existing POST tests did not have to change.
`sonde/web/origin.py` has the reasoning; `tests/test_origin.py` enumerates every
write route and checks both directions.

## The API router is the one thing here Authelia does not guard

`/api/v1` is served by its own Traefik router with no `authelia@file`, because a
program cannot do an interactive 2FA login. A bearer token checked in
`sonde/web/apikey.py` stands in for it, as a middleware over the whole prefix.

**`PathPrefix(`/api/v1`)` on the deployment's API router is the containment.** Widen it to
`/api` and `/api/status` — scheduler internals — loses Authelia. Drop it and the
whole admin surface does. The deployment's `make verify` and
`tests/test_api_auth.py` (where the deployment is checked out) both assert the
rule, and so does reverse-proxy's own test of the overlay; keep it that way.

Consequences for anything added later: a route added under `/api/v1` is
token-guarded before it is written, and a route added anywhere else is not
reachable with a token at all. Responses are assembled from explicit dict
literals, never by copying a row — `SELECT a.*` means a blocklist publishes the
next column added to `actors`. `tests/test_api.py` asserts every response
against a declared key allowlist, so adding a field means editing a test on
purpose. API.md is the contract other projects read; `/openapi.json` is off.

## Jinja macros must be imported `with context`

`{% from "_sort.html" import who %}` does **not** give the macro access to
`settings`, so the follow button silently never renders. Every import of
`_sort.html` carries `with context`, and a test enforces it.

## The CSS is compiled, and the CSP refuses inline script

`sonde/web/static/app.css` is built by `make css` (Tailwind 3.4.17's standalone
CLI, pinned by SHA-256) and committed. Tailwind finds classes by **reading
source files**, not rendered pages, so:

- A new class in a template renders unstyled until `make css` runs. CI's
  `make css-check` fails if the committed file is stale.
- A class assembled from parts, like `text-{{ align }}`, is never seen whole
  and silently goes missing. Spell it out in full:
  `{{ 'text-right' if align == 'right' else 'text-left' }}`. A test refuses
  the fragment form.

Every response carries `script-src 'self'` (`sonde/web/headers.py`). An
inline `<script>`, an `onerror=`/`onclick=` attribute or a third-party asset is
refused by the browser and by `tests/test_headers.py`. Behaviour goes in
`static/sonde.js`. The mobile eval reports any CSP violation and any rendered
class without a rule.

## Point the mobile eval at a POPULATED database

The env var is `DB_PATH`, not `SONDE_DB_PATH`. Getting it wrong starts the
server on a fresh empty `./sonde.db`, every page renders its empty state, and
the eval passes while testing nothing. Four real overflow bugs were sitting
behind that mistake — the dashboard tiles, both dashboard lists, and the
chart bar rows — none of which can overflow when there are no rows to render.

    DB_PATH=/path/to/real.db uv run --with playwright python -m evals.mobile_check

A grid or flex item defaults to `min-width: auto` and will not shrink below its
content however much its children truncate. `min-w-0` on the item is the fix;
truncating the children is not.

## Mobile: the static tests cannot prove a page fits

`tests/test_responsive.py` checks structure — tables wrapped, nav collapsing,
grids with a mobile base — and runs in the normal suite. It cannot detect actual
overflow. Only the browser can:

```
PLAYWRIGHT_SKIP_BROWSER_GC=1 uv run --with playwright playwright install chromium   # first run only; the env var keeps other projects' browsers
uv run --with playwright python -m evals.mobile_check  # needs a server running
```

Never add `overflow-x: hidden` to the body to silence a layout bug. It hides the
symptom, keeps the broken layout, and blinds the eval by clipping the evidence
it measures.

## Alerting never reports the past, and claims before it sends

`sonde/notify/alerts.py` emails when a notable account (GLOSSARY.md) arrives. Two invariants, both load-bearing:

**The watermark is only stamped when alerting is actually enabled.** It records
where the event log stood the first time alerting ran, and nothing before it is
ever alerted. If it were stamped on a disabled run, switching alerts on later
would be silent for the wrong reason; if it weren't stamped at all, deploying
the feature would email about every verified arrival of the past two days.

**The `verified_alerts` row is written before the send, not after.** A crash
mid-send therefore costs a missed alert, not a duplicate one — and a missed
alert isn't lost, because the daily digest lists the same arrival and reports
alerts that exhausted their three attempts. Reversing the order trades a
bounded, backstopped failure for an unbounded resend loop.

Consequences for anything added later: sending runs from `sonde/scheduler.py`
after each sweep, never inside `sync/runner.py` — SMTP latency must not extend
a sweep and an SMTP error must not fail one. The retry path is driven by the
15-minute head sweep, so there is no separate timer. A new alertable event kind
goes in `store.ALERT_EVENTS`; keying the claim table on the event id rather
than the DID is what lets someone leave and come back and be news twice.

**Likes and reposts** (`sonde/notify/interaction_alerts.py`, sonde#11) follow
the same two rules with their own state: a watermark on the highest
`interactions.id` (`interaction_alert_watermark` in `meta`) and a claim table,
`interaction_alerts`, keyed by interaction, so a repeat like is news again. The
15-minute notifications check runs after every head sweep **even with
`ENABLE_INTERACTION_ALERTS` off**, because the digest's notable likes section
needs the rows and follower counts. Nothing is claimed or sent 23:00–07:00
Pacific; the night goes out as one email at 07:00. Because the check writes
inbound rows between syncs, the 6-hourly interactions sync resumes inbound from
its own meta marker, `interactions_inbound_synced_to`, not from the table's
newest row — otherwise anything a capped check skipped would never be backfilled.
The scheduled sync commits a capped walk's cursor with its events and resumes
that walk on the next run. Its inbound and outbound coverage intervals record
what Bluesky returned, so the end of available history can leave a gap before
the prior watermark. The light check keeps a separate recent-notification marker.

## Both alert emails are multipart, and the pictures are inside

`sonde/notify/email_html.py` renders both shapes — cards for likes and reposts,
a list of people for arrivals — and attaches them. Three things about composing
that message cost an afternoon each to learn:

**`add_related()` on the message raises.** Call it on the HTML part
(`message.get_payload()[-1]`); on the message it is `Cannot convert
alternative to related`.

**`filename=` on a related part makes it an attachment.** Then the avatar is a
paperclip. No filename, and the disposition comes out `inline`.

**Gmail clips a message over 102 KB.** So `MARKUP_BUDGET` (24 KB) and a 60 KB
whole-message test are asserted; avatars are fetched, re-encoded by Pillow at
64 px, and embedded as `cid:` parts at most 12 per email, with initials for
anyone past the cap or whose fetch failed, and one shared PNG blue check for a
verified account (drawn in `email_html.check_png()`, attached only when the HTML
refers to it). Nothing in the HTML loads from a third party. `make
email-preview` renders both from made-up data.

**One email every `ALERT_INTERVAL_MINUTES` (30), both kinds together.** The gate
is `_alert_due()` in `scheduler.py`, keyed on the newest `sent_at` in either
claim table, and re-read after the arrival email so two kinds due at once can't
send twice in one sweep. It keys on when an email last left, not last was
attempted, so a failed send retries on the next sweep, and it allows five
minutes of slack because a sweep always measures the age a few seconds short.
The notifications *read* is deliberately not gated: the digest's notable-likes
section needs those rows at 15 minutes.

## `digest.gather()` reports a false problem outside the app process

`gather()` asks `authenticator.status()`, and the authenticator is per-process:
only the app logs in. So a digest built by hand (`docker exec -i sonde-app-1
python -` and calling `gather()`) always says *"Bluesky app password is set but
not authenticating"*, while the scheduled one does not. Call
`await authenticator.token()` first, or expect that line and ignore it. Found
2026-11-30 sending the first designed digest.

## A route test must stub `registry.spawn`

A POST to `/settings/sync/{kind}` or `/settings/batch/{key}` starts a real
job (`registry.spawn`) on the TestClient's event loop, against the shared
database connection and sometimes the live API. One test that let a rescore
run for real hung CI about half the time (2026-11-15): the run stalled in an
async fixture's teardown in `tests/test_depth.py` until the 10-minute cap.
Stubbing spawn there (548387a) gave five passing runs out of five. It never
reproduced on the Mac, so the exact mechanism is unproven. Stub spawn the way
`test_every_manual_trigger_resolves` does.

A test still running after 60 s prints every thread's stack
(`faulthandler_timeout` in pyproject.toml), so a new hang says where it is.
The scheduler isn't the cause: `create_app()` never attaches it, only
`sonde.main --schedule` does.

## Backups — deliberately incomplete

`follow_events` is the only table that cannot be re-fetched from Bluesky. A
nightly `VACUUM INTO` writes a snapshot to `/backup` (a host bind mount, 14 kept).

The deployment decides where the snapshots go after that.

Reading the live database from the host: it runs in **WAL mode**, so
`docker cp sonde-app-1:/data/sonde.db /tmp/x.db` alone gives you a database
that silently lacks the newest transactions — a sweep can have run and the copy
will not show it. Copy `sonde.db-wal` alongside it, or query in place read-only
(`docker exec -i sonde-app-1 python -c` with
`sqlite3.connect("file:/data/sonde.db?mode=ro", uri=True)`), or take a
`VACUUM INTO` snapshot.

## Agent skills

### Issue tracker

GitHub Issues on danhon/sonde, through `gh`; BUGS.md stays the ranked list of reproduced bugs. See `docs/agents/issue-tracker.md`.

### Triage labels

The five defaults: needs-triage, needs-info, ready-for-agent, ready-for-human, wontfix. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context. Until GLOSSARY.md and docs/adr/ exist, the design lives in PLAN.md, HISTORY.md and SCORING.md. See `docs/agents/domain.md`.
