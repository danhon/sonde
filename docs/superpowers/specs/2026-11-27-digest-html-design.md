# The daily digest as designed HTML — design

**Date:** 2026-11-27
**Status:** approved (Dan, 2026-11-27: "just design and ship it… then I'll provide feedback")
**Issue:** sonde#24

The digest already sends an HTML alternative, but it is bare `<p>`/`<ul>`: no
styling, no pictures, and nothing like the alert emails shipped hours earlier.
This makes it the third member of one family.

## What exists

`sonde/notify/digest.py` gathers a day — arrivals ranked by influence, returns,
renames, notable likes and reposts grouped by post, the counts, and a `problems`
list — and `render_html` turns it into unstyled markup. `render_text` is the
email that a watch and a lock screen see, and `worth_sending` decides whether
there is an email at all: a quiet day sends nothing, a broken day always sends.

## Decisions

**It is the alert family, at a day's scale.** Same palette, mono section
headings, inline CID avatars, the blue check, one shared renderer
(`sonde/notify/email_html.py`) — the digest imports `page`, `close`, `headline`,
`kicker`, `callout`, `person_row` and `cards` rather than growing a second one.

**Compact rows.** A digest can list twenty-five arrivals, twenty-five returns,
twenty-five renames and a day of likes; the alert's fuller row (bio, two links)
would push past Gmail's 102 KB clip. The digest's row drops the bio, makes the
name itself the link, and shows one fact line. Measured worst case on
2026-11-27: 92 KB of a 102 KB clip, from a test that builds exactly that day.

**Problems first, in a red block.** A broken day is the email's reason to exist,
so `NEEDS ATTENTION` is the first thing after the headline, in a red card that
survives Gmail's inversion.

**Twelve avatars, then initials.** The same fetch, the same cap, the same
fallback as the alerts: any failure means no picture and the digest still goes.

**The plain text and the subject stay byte-identical.** The HTML is the
alternative, not a replacement. `render_text` and `Digest.subject` were not
touched.

**What it reports does not change.** Same sections, same ordering, same
`limit=25` truncation with "… and N more", same quiet-day line, same footer.

## What this does not do

Add departures to the email (deliberately absent: the digest reports additions
and the total, and `/changes` is where departures live). Change when the digest
is sent or whether it is sent at all. Change the alert emails.

## Verification

`tests/test_digest_html.py` (10 cases: sections, counts, escaping, check,
avatars matched to parts, quiet day, the permanent gap, plain text and subject
unchanged, worst-case size) plus the existing `test_digest.py`, unchanged.
`make email-preview` now writes `digest.html` alongside the two alert shapes,
from made-up data with one problem line so the red block is visible.
