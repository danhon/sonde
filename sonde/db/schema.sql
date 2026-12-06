-- sonde base schema. Migrations are applied at startup (see store.migrate).

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- Everything known about a person, whether they currently follow us or not.
CREATE TABLE IF NOT EXISTS actors (
    did                     TEXT PRIMARY KEY,
    handle                  TEXT,
    display_name            TEXT,
    avatar_url              TEXT,
    description             TEXT,
    account_created_at      TEXT,
    labels                  TEXT,     -- JSON array of label values
    followers_count         INTEGER,
    follows_count           INTEGER,
    posts_count             INTEGER,
    verified_status         TEXT,     -- valid / invalid / none
    trusted_verifier_status TEXT,     -- valid / invalid / none
    verifications           TEXT,     -- JSON array of verificationView
    affinity_sampled        INTEGER,
    affinity_exact          INTEGER,
    last_post_at            TEXT,
    profile_fetched_at      TEXT,
    unservable_since        TEXT,     -- requested from getProfiles, not returned
    institution_id          INTEGER,  -- best-evidence match, M6
    institution_name        TEXT,
    institution_score       REAL,
    institution_confidence  REAL,
    institution_method      TEXT,
    institution_role        TEXT,
    verified_affinity       INTEGER,
    enriched_at             TEXT,
    influence_score         REAL,
    score_components        TEXT,     -- JSON
    first_indexed_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_actors_score      ON actors (influence_score DESC);
CREATE INDEX IF NOT EXISTS idx_actors_followers  ON actors (followers_count DESC);
CREATE INDEX IF NOT EXISTS idx_actors_verified   ON actors (verified_status);
CREATE INDEX IF NOT EXISTS idx_actors_handle     ON actors (handle);
CREATE INDEX IF NOT EXISTS idx_actors_stale      ON actors (profile_fetched_at);

-- Whether an actor follows us, and since when.
CREATE TABLE IF NOT EXISTS follower_state (
    did           TEXT PRIMARY KEY REFERENCES actors (did) ON DELETE CASCADE,
    is_current    INTEGER NOT NULL DEFAULT 1,
    backfilled    INTEGER NOT NULL DEFAULT 0,
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    missed_sweeps INTEGER NOT NULL DEFAULT 0,
    lost_at       TEXT,
    list_rank     INTEGER
);

CREATE INDEX IF NOT EXISTS idx_fs_current ON follower_state (is_current);
CREATE INDEX IF NOT EXISTS idx_fs_first   ON follower_state (first_seen_at DESC);

-- Append-only history. Never pruned; this is the table the backup exists for.
CREATE TABLE IF NOT EXISTS follow_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    did         TEXT NOT NULL,
    event       TEXT NOT NULL,   -- followed / departed / returned / handle_changed
    reason      TEXT,            -- unfollow / gone / unknown
    detail      TEXT,
    detected_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_did  ON follow_events (did);
CREATE INDEX IF NOT EXISTS idx_events_time ON follow_events (detected_at DESC);

-- Accounts we follow, for mutual detection and as the affinity index source.
CREATE TABLE IF NOT EXISTS my_follows (
    did          TEXT PRIMARY KEY,
    last_seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_snapshots (
    day                 TEXT PRIMARY KEY,
    followers_tracked   INTEGER,
    followers_reported  INTEGER,
    verified_total      INTEGER,
    mutuals_total       INTEGER,
    gained              INTEGER,
    lost                INTEGER
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    kind              TEXT NOT NULL,
    started_at        TEXT NOT NULL,
    ended_at          TEXT,
    completed         INTEGER NOT NULL DEFAULT 0,
    status            TEXT NOT NULL DEFAULT 'running',
    pages_fetched     INTEGER NOT NULL DEFAULT 0,
    head_capped       INTEGER,          -- NULL for head runs before this was recorded
    actors_seen       INTEGER NOT NULL DEFAULT 0,
    new_followers     INTEGER NOT NULL DEFAULT 0,
    lost_followers    INTEGER NOT NULL DEFAULT 0,
    profiles_hydrated INTEGER NOT NULL DEFAULT 0,
    api_calls         INTEGER NOT NULL DEFAULT 0,
    error             TEXT
);

CREATE INDEX IF NOT EXISTS idx_runs_started ON sync_runs (started_at DESC);

-- Small key/value store for counters that outlive a run.
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- ---------------------------------------------------------------- M6

-- Institutions are editorial: what a masthead is worth is the user's call.
-- Seeded from SEED_INSTITUTIONS plus every verification issuer seen in a sweep.
CREATE TABLE IF NOT EXISTS institutions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL UNIQUE,
    weight        REAL NOT NULL DEFAULT 1.0,
    verifier_did  TEXT,
    domains       TEXT,     -- JSON array
    aliases       TEXT,     -- JSON array
    discovered_at TEXT,
    roster_fetched_at TEXT,
    notes         TEXT
);

-- Who an institution has verified — from listRecords against the verifier's repo.
CREATE TABLE IF NOT EXISTS institution_roster (
    institution_id INTEGER NOT NULL REFERENCES institutions (id) ON DELETE CASCADE,
    did            TEXT NOT NULL,
    handle         TEXT,
    created_at     TEXT,
    PRIMARY KEY (institution_id, did)
);

CREATE INDEX IF NOT EXISTS idx_roster_did ON institution_roster (did);

-- The accounts whose follow lists seed the affinity index. Kept so the sample
-- is reproducible and its drift visible.
CREATE TABLE IF NOT EXISTS affinity_sources (
    did           TEXT PRIMARY KEY,
    handle        TEXT,
    follows_count INTEGER,
    weight        REAL,      -- selectivity weight applied to each of its hits
    is_verified   INTEGER NOT NULL DEFAULT 0,
    pages_fetched INTEGER,
    fetched_at    TEXT
);

-- ---------------------------------------------------------------- M9-M11

-- Three most recent posts per follower. Replaced wholesale on each fetch;
-- this is a display and classification signal, not an archive.
CREATE TABLE IF NOT EXISTS posts (
    did          TEXT NOT NULL,
    uri          TEXT NOT NULL,
    text         TEXT,
    indexed_at   TEXT,
    like_count   INTEGER,
    repost_count INTEGER,
    reply_count  INTEGER,
    is_repost    INTEGER NOT NULL DEFAULT 0,
    fetched_at   TEXT NOT NULL,
    PRIMARY KEY (did, uri)
);

CREATE INDEX IF NOT EXISTS idx_posts_did  ON posts (did, indexed_at DESC);

-- Overlapping groups. Definitions are seeded but editable.
CREATE TABLE IF NOT EXISTS groups (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    slug        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    description TEXT,
    created_at  TEXT,
    -- Delete is archive. The row surviving is exactly what stops seed_groups()
    -- re-inserting a seeded slug on the next classify run.
    archived_at TEXT,
    -- Slug of the group this one was merged into, if it was. The source is
    -- archived rather than deleted so its URL keeps resolving and the trail
    -- back to where its members went is not lost.
    merged_into TEXT
);

-- Many-to-many: a follower can be a journalist AND a newsletter writer.
-- Every membership records how it was decided so it can be argued with.
CREATE TABLE IF NOT EXISTS group_members (
    group_id   INTEGER NOT NULL REFERENCES groups (id) ON DELETE CASCADE,
    did        TEXT NOT NULL,
    tier       TEXT NOT NULL,      -- affiliation / wikidata / domain / text / propagation / manual
    confidence REAL NOT NULL DEFAULT 0.5,
    evidence   TEXT,               -- the snippet or fact that decided it
    source_url TEXT,
    confirmed  INTEGER,            -- NULL = unreviewed, 1 = confirmed, 0 = rejected
    created_at TEXT NOT NULL,
    -- When a human last tagged or untagged this row. created_at belongs to
    -- whichever job inserted it first, so it cannot answer "what did I tag
    -- this week".
    decided_at TEXT,
    PRIMARY KEY (group_id, did)
);

CREATE INDEX IF NOT EXISTS idx_gm_did       ON group_members (did);
CREATE INDEX IF NOT EXISTS idx_gm_unreviewed ON group_members (confirmed, confidence DESC);

-- Curated moderation lists (skywatch.blue and any other curator).
CREATE TABLE IF NOT EXISTS moderation_lists (
    uri          TEXT PRIMARY KEY,
    curator      TEXT NOT NULL,
    name         TEXT NOT NULL,
    purpose      TEXT,
    description  TEXT,
    enabled      INTEGER NOT NULL DEFAULT 1,   -- per-list opt-out
    member_count INTEGER,
    fetched_at   TEXT
);

CREATE TABLE IF NOT EXISTS moderation_list_members (
    list_uri TEXT NOT NULL REFERENCES moderation_lists (uri) ON DELETE CASCADE,
    did      TEXT NOT NULL,
    PRIMARY KEY (list_uri, did)
);

CREATE INDEX IF NOT EXISTS idx_mlm_did ON moderation_list_members (did);

-- Dismissed warnings. Kept as an append-only log rather than a boolean, so
-- "I dismissed that" is answerable later with what exactly was dismissed.
CREATE TABLE IF NOT EXISTS notice_dismissals (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    kind         TEXT NOT NULL,     -- e.g. invalid_verification
    signature    TEXT NOT NULL,     -- what the warning was about, hashed
    summary      TEXT NOT NULL,     -- human-readable, frozen at dismissal time
    detail       TEXT,              -- JSON: the subjects it covered
    dismissed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_notice_kind ON notice_dismissals (kind, dismissed_at DESC);

-- ---------------------------------------------------------------- M8

-- Organisations, not just news outlets. Weight defaults from Wikidata
-- notability so Signal and the WSJ get sensible values with no list to keep.
CREATE TABLE IF NOT EXISTS organisations (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT NOT NULL UNIQUE,
    kind         TEXT,          -- news / tech / nonprofit / academic / government / publisher / newsletter
    weight       REAL NOT NULL DEFAULT 0.7,
    wikidata_id  TEXT,
    sitelinks    INTEGER,
    domains      TEXT,          -- JSON array
    aliases      TEXT,          -- JSON array
    url          TEXT,
    discovered_at TEXT,
    weight_locked INTEGER       -- 1 = a human set this; automation must not move it
);

-- A person can hold several affiliations of different kinds at once, which the
-- single institution_* column set could not express.
CREATE TABLE IF NOT EXISTS affiliations (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    did          TEXT NOT NULL,
    org_id       INTEGER REFERENCES organisations (id) ON DELETE CASCADE,
    org_name     TEXT NOT NULL,
    role         TEXT,
    kind         TEXT NOT NULL,   -- employment / leadership / founder / own_publication / board / academic / former
    method       TEXT NOT NULL,   -- attested / domain / roster / wikidata / corroborated / claimed / link / manual
    confidence   REAL NOT NULL DEFAULT 0.5,
    note         TEXT,
    url          TEXT,
    source_url   TEXT,            -- where the claim came from; mandatory in spirit
    confirmed    INTEGER,         -- NULL unreviewed, 1 confirmed, 0 rejected
    first_seen_at TEXT NOT NULL,
    UNIQUE (did, org_name, kind)
);

CREATE INDEX IF NOT EXISTS idx_aff_did ON affiliations (did);
CREATE INDEX IF NOT EXISTS idx_aff_unreviewed ON affiliations (confirmed, confidence DESC);

-- Proposed groups awaiting a decision. Nothing here is a group until accepted.
CREATE TABLE IF NOT EXISTS group_candidates (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,     -- occupation / link / organisation / phrase / cluster
    term        TEXT NOT NULL,
    label       TEXT NOT NULL,
    member_count INTEGER NOT NULL DEFAULT 0,
    why         TEXT,
    decided     INTEGER,           -- NULL undecided, 1 accepted, 0 rejected
    decided_at  TEXT,
    accepted_group_id INTEGER REFERENCES groups (id),
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT,
    retired_at TEXT,
    UNIQUE (kind, term)
);

-- Follow-graph edges: which sampled source follows which follower. The affinity
-- build already computes these and threw them away, keeping only the weighted
-- sum. Propagation needs the edges themselves — two followers with similar
-- source sets are similar people.
CREATE TABLE IF NOT EXISTS affinity_edges (
    source_did TEXT NOT NULL,
    did        TEXT NOT NULL,
    PRIMARY KEY (source_did, did)
);

CREATE INDEX IF NOT EXISTS idx_edges_did ON affinity_edges (did);

-- ---------------------------------------------------------------- M14

-- Interactions, append-only. The notification API's retention window is finite
-- and undocumented, so sonde accumulates its own history: the score gets better
-- the longer it runs. Same reasoning that makes follow_events irreplaceable.
CREATE TABLE IF NOT EXISTS interactions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    did        TEXT NOT NULL,      -- the other person
    direction  TEXT NOT NULL,      -- inbound / outbound
    kind       TEXT NOT NULL,      -- like / repost / reply / quote / mention
    uri        TEXT,               -- the interacting record
    subject    TEXT,               -- the post it concerns
    thread     TEXT,               -- root of the thread, for conversation detection
    reply_parent TEXT,             -- immediate parent, when captured from an inbound reply record
    occurred_at TEXT NOT NULL,
    UNIQUE (did, direction, kind, uri)
);

CREATE INDEX IF NOT EXISTS idx_int_did  ON interactions (did, occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_int_time ON interactions (occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_int_thread ON interactions (thread);
CREATE INDEX IF NOT EXISTS idx_int_inbound_post_subject ON interactions (subject)
    WHERE direction = 'inbound' AND kind IN ('like', 'repost', 'reply', 'quote');
CREATE INDEX IF NOT EXISTS idx_int_reply_time ON interactions (julianday(occurred_at))
    WHERE kind = 'reply';

CREATE TABLE IF NOT EXISTS follow_up_states (
    kind          TEXT NOT NULL CHECK (kind IN ('reply', 'reconnect')),
    evidence_id   INTEGER NOT NULL REFERENCES interactions(id) ON DELETE CASCADE,
    state         TEXT NOT NULL CHECK (state IN ('open', 'snoozed', 'done')),
    snoozed_until TEXT,
    revision      INTEGER NOT NULL CHECK (revision > 0),
    PRIMARY KEY (kind, evidence_id),
    CHECK ((state = 'snoozed') = (snoozed_until IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS audience_segments (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    name     TEXT NOT NULL COLLATE NOCASE UNIQUE,
    filters  TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1
);

-- Who you and a follower both know: accounts you follow that also follow them.
-- Exactly what `getKnownFollowers` returns, stored because the relevance job
-- already pages through these profiles and previously kept only the count.
--
-- Separate from `affinity_edges` on purpose. That table is a SAMPLE — 590 of
-- 4,435 follows — and answers the same question approximately for everyone.
-- Named lookups can stop at the scoring cap. Keep their coverage even if
-- they found nobody, and leave legacy sightings without a completeness claim.
CREATE TABLE IF NOT EXISTS known_followers (
    did        TEXT NOT NULL,     -- the follower whose page this is
    known_did  TEXT NOT NULL,     -- someone I follow who also follows them
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (did, known_did)
);

CREATE INDEX IF NOT EXISTS idx_kf_did ON known_followers (did);
CREATE INDEX IF NOT EXISTS idx_kf_source ON known_followers (known_did, did);

CREATE TABLE IF NOT EXISTS known_follower_lookups (
    did        TEXT PRIMARY KEY,
    status     TEXT NOT NULL CHECK (status IN ('complete', 'capped', 'partial')),
    fetched_at TEXT NOT NULL
);

-- One witness per person, with both origins if both collected the same edge.
-- Consumers apply their own visibility, follow and Circle eligibility rules.
CREATE VIEW IF NOT EXISTS shared_connection_evidence AS
    SELECT k.did, k.known_did AS source_did, 1 AS named, k.fetched_at AS named_at,
           EXISTS (SELECT 1 FROM affinity_edges e
                    WHERE e.source_did = k.known_did AND e.did = k.did) AS sampled
      FROM known_followers k WHERE k.did <> k.known_did
    UNION ALL
    SELECT e.did, e.source_did, 0, NULL, 1
      FROM affinity_edges e WHERE e.did <> e.source_did
       AND NOT EXISTS (SELECT 1 FROM known_followers k
                       WHERE k.did = e.did AND k.known_did = e.source_did);

-- ---------------------------------------------------------------- M28

-- One row per verified arrival an alert email was attempted for.
--
-- The row is written BEFORE the send, not after, and that ordering is the
-- whole design: a crash between claiming and sending costs a missed alert
-- rather than a duplicate one, and a missed alert is not lost — the daily
-- digest lists the same arrival a few hours later. Recording afterwards would
-- trade a bounded, backstopped failure for an unbounded resend loop.
--
-- Keyed on the follow_events row rather than the DID, because someone can
-- unfollow and come back and that second arrival is a second piece of news.
CREATE TABLE IF NOT EXISTS verified_alerts (
    event_id   INTEGER PRIMARY KEY,   -- follow_events.id that triggered it
    did        TEXT NOT NULL,
    claimed_at TEXT NOT NULL,
    sent_at    TEXT,                  -- NULL until the email actually left
    attempts   INTEGER NOT NULL DEFAULT 0,
    error      TEXT
);

CREATE INDEX IF NOT EXISTS idx_valerts_unsent ON verified_alerts (sent_at);

-- Notable like and repost alerts (sonde#11): one row per interaction emailed,
-- written BEFORE the send, like `verified_alerts`. Keyed by the interaction,
-- not the person, so a repeat like from the same account is news again.
CREATE TABLE IF NOT EXISTS interaction_alerts (
    interaction_id INTEGER PRIMARY KEY,   -- interactions.id
    did        TEXT NOT NULL,
    claimed_at TEXT NOT NULL,
    sent_at    TEXT,                      -- NULL until the email actually left
    attempts   INTEGER NOT NULL DEFAULT 0,
    error      TEXT
);

CREATE INDEX IF NOT EXISTS idx_ialerts_unsent ON interaction_alerts (sent_at);

-- The first line of the operator's own posts, for the alert email. getPosts
-- once per post, not once per email: a popular post is liked all day.
CREATE TABLE IF NOT EXISTS post_previews (
    uri        TEXT PRIMARY KEY,
    text       TEXT,
    fetched_at TEXT NOT NULL
);

-- Bot reporting keeps the receiving account explicit, independent of Sonde's
-- personal interactions. The same mention can be delivered to multiple bots.
CREATE TABLE IF NOT EXISTS bot_accounts (
    did             TEXT PRIMARY KEY,
    label           TEXT NOT NULL,
    handle          TEXT,
    enrolled_at     TEXT NOT NULL,
    last_attempt_at TEXT,
    last_sync_at    TEXT,
    last_error      TEXT,
    active          INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS bot_actors (
    did                     TEXT PRIMARY KEY,
    handle                  TEXT,
    display_name            TEXT,
    avatar_url              TEXT,
    verified_status         TEXT,
    trusted_verifier_status TEXT,
    followers_count         INTEGER,
    counts_at               TEXT,
    labels                  TEXT
);

CREATE TABLE IF NOT EXISTS bot_interactions (
    account_did TEXT NOT NULL REFERENCES bot_accounts(did),
    kind        TEXT NOT NULL CHECK (kind IN ('like', 'repost', 'quote', 'reply', 'mention')),
    uri         TEXT NOT NULL,
    actor_did   TEXT NOT NULL,
    subject_uri TEXT,
    occurred_at TEXT NOT NULL,
    PRIMARY KEY (account_did, kind, uri)
);
CREATE INDEX IF NOT EXISTS idx_bot_interactions_time ON bot_interactions (account_did, occurred_at);

CREATE TABLE IF NOT EXISTS bot_posts (
    account_did  TEXT NOT NULL REFERENCES bot_accounts(did),
    uri          TEXT NOT NULL,
    kind         TEXT NOT NULL CHECK (kind IN ('original', 'quote', 'reply')),
    text         TEXT NOT NULL,
    published_at TEXT NOT NULL,
    PRIMARY KEY (account_did, uri)
);
CREATE INDEX IF NOT EXISTS idx_bot_posts_time ON bot_posts (account_did, published_at);

CREATE TABLE IF NOT EXISTS bot_coverage (
    account_did TEXT NOT NULL REFERENCES bot_accounts(did),
    stream      TEXT NOT NULL CHECK (stream IN ('interactions', 'posts')),
    starts_at   TEXT NOT NULL,
    ends_at     TEXT NOT NULL CHECK (ends_at >= starts_at),
    PRIMARY KEY (account_did, stream, starts_at)
);
