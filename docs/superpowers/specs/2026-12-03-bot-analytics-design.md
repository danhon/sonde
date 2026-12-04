# Bot analytics

## Scope

Each enrolled Bluesky account has a separate bot report. Sonde keys the reporting history to the account's DID so that a handle change preserves it. Existing personal-account reports continue to cover the operator's Bluesky account.

Sonde collects each bot account's authenticated notifications, imports available history on enrollment, and shows coverage dates and gaps. The dashboard counts captured inbound likes, reposts, quotes, replies, and mentions by kind. [Collection decision](../../adr/0001-collect-bot-interactions-from-bluesky-notifications.md)

Enrollment uses a host-side account list. Each entry names a dedicated app password stored separately from the list. The dashboard shows collection status for each bot.

## Dashboard

- Each bot report shows inbound activity by kind over time, distinct actors, and published posts. The operator can filter original posts, quote posts, and replies.
- Each account's timeline counts the interactions it received. A single message mentioning two enrolled bots contributes one mention to each timeline. A response contributes to a post's metrics when it identifies that post directly. A standalone mention contributes to the account timeline.
- The comparison per post uses the median number of responses in the first 24 hours, across completed windows with collection coverage and including posts with zero responses. Later responses still appear on the timeline.
- Clicking a day, interaction kind, or post shows the captured events and links back to Bluesky.

## Email

The dashboard and digest use Pacific calendar days. The combined Bot digest runs at 2 p.m. Pacific for the previous calendar day and sends when that day has captured inbound activity or a collection problem. Each bot section shows counts by kind and up to three examples of notable activity, with a link to the dated report. Sonde's existing notability and visibility rules apply.
