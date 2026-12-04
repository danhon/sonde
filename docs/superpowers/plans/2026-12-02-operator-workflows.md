# Operator Workflows Implementation Plan

> Run each feature's route tests before and after implementation. Use the full suite and populated browser views to verify integration.

Sonde has three useful stores of evidence that are hard to act on from its existing pages. The follower list can't preserve a recurring audience question, the interaction leaderboard groups by person, and the relationship score measures strength at the account level. The new workflows use the existing SQLite database and server-rendered FastAPI app.

## Design constraints

Keep the three views on the operator's web surface. Route all writes through the existing same-origin middleware and keep them in SQLite. Use captured interactions as observations. Show the historical and scope limits where they affect interpretation. Apply the same hidden-account and logged-out visibility rules to all three views. Use the existing Jinja templates, CSS build and DID-based profile links.

## Tasks

1. **Audience segments.** Build a live query over follower state with current/former status, active circle membership, verification, mutual status, search, and captured interaction activity. Save a named query and allow reopening, updating and deleting it. Show the match count and paginate the rows. Test live membership after a change, privacy exclusion, missing circles and filter-preserving navigation.
2. **Post responses.** Group inbound likes, reposts, replies and quotes by the operator's post URI. Expose window and ranking controls, distinct people, per-kind counts, current/former follower breakdown and a linked detail view. Use cached text where available. Test duplicate people across kinds, privacy, scope, sorting and the detail view.
3. **Follow-ups.** Surface recent inbound replies with no later outbound reply in the same thread, plus previously reciprocal conversations that went quiet. Allow snoozing and completion against the evidence shown, so later activity can bring a person back when appropriate. Test out-of-thread replies, expired snoozes and fresh evidence after completion.
4. **Follow suggestions.** Merge named and sampled paths by source DID and exclude people the operator already follows. Surface direct reply exchanges alongside graph evidence. Require separate sources for the two sides of a circle crossover. Test visibility, duplicate sightings, weak single-edge evidence, and the relative weight of a single conversation.
5. **Arrival evidence.** Compare captured responses to the operator's posts in adjacent windows before each arrival. Use exact follow time when it can be tied to the episode. Fall back to sweep detection and show the evidence for each post.
6. **Audience history.** Compare membership at the end of two UTC dates. Start from observed follower state and replay arrivals, departures and returns. Show who left and rejoined between dates and label current profile and circle data.
7. **Circle crossovers.** Find circle pairs with distinct confirmed sources following the same people. Show both sides of each path, the size of the pair's overlap, and the suggestions that the operator could follow.
8. **Measurement audit.** Compare the reported-to-tracked gap with daily movement and full-sweep outcomes. Show failed, interrupted and held runs even on days without snapshots.
9. **Integration.** Add entry points from Followers, Interactions, Relationships and Discover circles. Open all eight views from the review page. Run the suite, rebuild CSS, and exercise the views in a browser against a disposable copy of a real backup.

## Findings from code and data

- The affinity sync keeps sampled edges only when the destination is already a follower. The review combines those edges with stored named connections and captured replies. Broader discovery would require collecting candidate edges the current sweep drops. [Affinity sync](../../../sonde/sync/affinity.py)
- On a populated review database, a single reply exchange could outrank stronger shared-connection evidence. The ranking now caps the reply bonus. [Follow suggestions](../../../sonde/db/follow_suggestions.py)
- Arrival evidence compares adjacent windows. Capture gaps and the use of first detection as a fallback limit what the comparison can establish. [Arrival evidence](../../../sonde/db/arrival_evidence.py)
- Audience history distinguishes people who left and returned between snapshots. The measurement audit shows the gap between Bluesky's reported count and Sonde's tracked count. [Audience history](../../../sonde/db/audience_history.py) · [Measurement audit](../../../sonde/db/prototypes.py)
- Cold database initialization can race through column migrations. Eight concurrent first reads against a fresh database produced six duplicate-column errors. This is a separate store lifecycle fix. [Database startup](../../../sonde/db/store.py)
