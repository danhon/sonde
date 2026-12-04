# Bot Analytics Implementation Plan

> For agentic workers, use subagent-driven development or executing plans. Steps use checkboxes for tracking.

**Goal** — Deliver authenticated per-bot collection, a dashboard, and a combined daily email for enrolled Bluesky bots.

**Architecture** — Collect notifications and bot posts with separate sessions and store the streams by recipient DID. Dashboard and email consume the same visible events and coverage intervals. Reuse Sonde’s web access boundary, scheduler, shared API limiter, and mail styles.

**Tech stack** — Existing Python, FastAPI, APScheduler, SQLite, and Jinja.

**Spec** — [Bot analytics](../specs/2026-12-03-bot-analytics-design.md)

## Global constraints

Bluesky account identity follows DID. Keep bot collection credentials separate from the account list and personal account. The dashboard and digest use Pacific calendar days. Production changes require a separate rollout.

## Review focus

- A mention delivered to two bots appears once in each report, including after replay.
- A capped or failed fetch leaves coverage uncertain where it did not complete.
- A post with zero responses enters the median only after a fully covered first 24 hours.
- Midnight boundaries follow Pacific civil time, including 23- and 25-hour days.
- A quiet day suppresses mail and a collection problem makes it reportable.

## Tasks

- [x] Test recipient isolation, identity checks, replay, post attribution and partial collection in `tests/test_bot_collection.py`. Implement host configuration in `sonde/bot_accounts.py`, storage in `sonde/db/bot_analytics.py`, and scheduled collection in `sonde/sync/bot_analytics.py`.
- [x] Test per-bot filters, distinct actors, gaps, and median eligibility in `tests/test_bot_dashboard.py`. Build the portfolio and per-account dashboard using the shared account, event, post, and coverage reads.
- [x] Test prior-day delivery, cutoff, quiet days, examples, and duplicate suppression in `tests/test_bot_digest.py`. Implement the combined Bot digest from the same reporting data and attach the scheduler at 2 p.m. Pacific.
- [x] Build CSS, verify enrollment controls and protected routes, run the suite, and exercise a populated browser view.
