-- ============================================================
-- Instagram Saves DB — Supabase schema
-- ============================================================
-- This database is dedicated to storing everything related to
-- your Instagram saved posts. All tables live in the default
-- public schema.
-- ============================================================

-- Enable pgvector for future semantic search (run once per DB)
-- CREATE EXTENSION IF NOT EXISTS vector;

-- ------------------------------------------------------------
-- saved_posts
-- One row per Instagram post ever saved.
-- Dedup key: pk (Instagram's stable numeric post ID).
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS saved_posts (
    -- Identity
    pk              BIGINT          PRIMARY KEY,          -- IG numeric post ID (stable forever)
    code            TEXT            NOT NULL UNIQUE,      -- shortcode, e.g. "DcE27ryBoad"
    ig_url          TEXT            NOT NULL,             -- https://www.instagram.com/reel/{code}/

    -- Media classification
    media_type      SMALLINT        NOT NULL,             -- 1=Photo  2=Video/Reel  8=Carousel
    product_type    TEXT,                                 -- 'clips', 'feed', etc.

    -- Content
    caption         TEXT,
    taken_at        TIMESTAMPTZ     NOT NULL,             -- when the original post was published
    first_seen_at   TIMESTAMPTZ     NOT NULL DEFAULT now(), -- when WE first ingested it (proxy for saved_at)

    -- Author
    author_ig_pk    TEXT            NOT NULL,
    author_username TEXT            NOT NULL,
    author_full_name TEXT,

    -- Expiring CDN source URLs — refresh before downloading
    video_url       TEXT,
    thumbnail_url   TEXT,
    video_duration  REAL,
    has_audio       BOOLEAN,
    location_name   TEXT,

    -- Worker state (populated by separate workers)
    downloaded_at        TIMESTAMPTZ,
    local_video_path     TEXT,
    local_thumbnail_path TEXT,
    transcript           TEXT,           -- populated by transcription worker
    transcript_json      JSONB,          -- raw Speechmatics result (speaker labels etc.)
    transcript_status    TEXT            NOT NULL DEFAULT 'pending',
    transcribed_at       TIMESTAMPTZ,    -- when the transcript was finalized
    embedded_at          TIMESTAMPTZ,    -- when caption+transcript were embedded
    media_skipped        BOOLEAN         NOT NULL DEFAULT FALSE,  -- permanently skip 403 failures
    notes                TEXT,           -- user-authored notes (added via MyBrainHub FE)
    -- embedding         vector(1536),   -- uncomment after: CREATE EXTENSION vector;

    -- Full raw instagrapi dump — never lose data
    raw_json        JSONB           NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_saved_posts_taken_at      ON saved_posts (taken_at DESC);
CREATE INDEX IF NOT EXISTS idx_saved_posts_first_seen_at ON saved_posts (first_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_saved_posts_author        ON saved_posts (author_username);
CREATE INDEX IF NOT EXISTS idx_saved_posts_media_type    ON saved_posts (media_type);
CREATE INDEX IF NOT EXISTS idx_saved_posts_raw_json      ON saved_posts USING gin (raw_json);

-- ------------------------------------------------------------
-- reel_jobs
-- Durable queue for reel video processing (new in migration 008).
-- Enqueuers (Telegram ingest, backfill_reels.py) insert 'pending'
-- rows; reel-worker claims them with SELECT ... FOR UPDATE
-- SKIP LOCKED. Partial unique index = one active job per post.
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS reel_jobs (
    id            SERIAL PRIMARY KEY,
    saved_post_pk BIGINT NOT NULL REFERENCES saved_posts(pk) ON DELETE CASCADE,
    status        TEXT NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending', 'processing', 'done', 'failed', 'skipped')),
    attempts      INT NOT NULL DEFAULT 0,
    last_error    TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS reel_jobs_one_active_per_post
    ON reel_jobs (saved_post_pk)
    WHERE status IN ('pending', 'processing');

CREATE INDEX IF NOT EXISTS reel_jobs_status_idx
    ON reel_jobs (status);

-- ------------------------------------------------------------
-- saved_post_resources
-- Child rows for Carousel posts (media_type = 8).
-- Each carousel slide gets one row here.
-- Single-media posts (Reels/Photos) have no rows here.
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS saved_post_resources (
    id                   SERIAL      PRIMARY KEY,
    post_pk              BIGINT      NOT NULL REFERENCES saved_posts (pk) ON DELETE CASCADE,
    position             SMALLINT    NOT NULL,        -- 0-indexed slide order
    media_type           SMALLINT    NOT NULL,        -- 1=Photo  2=Video
    video_url            TEXT,
    thumbnail_url        TEXT,
    local_video_path     TEXT,
    local_thumbnail_path TEXT,
    media_skipped        BOOLEAN         NOT NULL DEFAULT FALSE,
    UNIQUE (post_pk, position)
);

CREATE INDEX IF NOT EXISTS idx_resources_post_pk ON saved_post_resources (post_pk);

-- ============================================================
-- Collections + ingest jobs (migrations/001_collections.sql)
-- ============================================================

CREATE TABLE IF NOT EXISTS collections (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name        TEXT NOT NULL,
    slug        TEXT NOT NULL UNIQUE,
    description TEXT,
    is_system   BOOLEAN NOT NULL DEFAULT FALSE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_collections_name_lower
    ON collections (lower(name));

CREATE TABLE IF NOT EXISTS saved_post_collections (
    post_pk         BIGINT NOT NULL REFERENCES saved_posts (pk) ON DELETE CASCADE,
    collection_id   UUID NOT NULL REFERENCES collections (id) ON DELETE CASCADE,
    added_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    source          TEXT NOT NULL,
    PRIMARY KEY (post_pk, collection_id)
);

CREATE INDEX IF NOT EXISTS idx_spc_collection
    ON saved_post_collections (collection_id);

CREATE TABLE IF NOT EXISTS ingest_jobs (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    url             TEXT NOT NULL,
    normalized_url  TEXT,
    collection_id   UUID REFERENCES collections (id),
    source          TEXT NOT NULL,          -- telegram | ios_shortcut | api
    status          TEXT NOT NULL DEFAULT 'pending',  -- pending | done | failed
    result_pk       BIGINT REFERENCES saved_posts (pk),
    error           TEXT,
    telegram_chat_id    BIGINT,
    telegram_message_id BIGINT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    processed_at    TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_ingest_jobs_created
    ON ingest_jobs (created_at DESC);

-- Seed system collections
INSERT INTO collections (name, slug, is_system)
VALUES
    ('Inbox', 'inbox', TRUE),
    ('Instagram Saves', 'instagram-saves', TRUE)
ON CONFLICT (slug) DO NOTHING;

-- Assign all existing saved_posts to "Instagram Saves"
INSERT INTO saved_post_collections (post_pk, collection_id, source)
SELECT p.pk, c.id, 'ig_backfill'
FROM saved_posts p
CROSS JOIN collections c
WHERE c.slug = 'instagram-saves'
ON CONFLICT DO NOTHING;

-- Track recency so the Telegram menu can order collections by last use.
ALTER TABLE collections
    ADD COLUMN IF NOT EXISTS last_used_at TIMESTAMPTZ NOT NULL DEFAULT now();

CREATE INDEX IF NOT EXISTS idx_collections_last_used
    ON collections (last_used_at DESC NULLS LAST);                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       