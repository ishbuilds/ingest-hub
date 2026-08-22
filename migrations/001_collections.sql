-- ============================================================
-- 001_collections.sql — Collections + ingest jobs
-- Applies cleanly on top of the existing saved_posts /
-- saved_post_resources schema.
-- ============================================================

-- gen_random_uuid() is built-in on PostgreSQL 13+ (Supabase 15+).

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

-- ------------------------------------------------------------
-- Seed system collections
-- ------------------------------------------------------------
INSERT INTO collections (name, slug, is_system)
VALUES
    ('Inbox', 'inbox', TRUE),
    ('Instagram Saves', 'instagram-saves', TRUE)
ON CONFLICT (slug) DO NOTHING;

-- ------------------------------------------------------------
-- Assign all existing saved_posts to "Instagram Saves"
-- ------------------------------------------------------------
INSERT INTO saved_post_collections (post_pk, collection_id, source)
SELECT p.pk, c.id, 'ig_backfill'
FROM saved_posts p
CROSS JOIN collections c
WHERE c.slug = 'instagram-saves'
ON CONFLICT DO NOTHING;

-- ------------------------------------------------------------
-- Bump collections with a last_used_at column for recency-based
-- ordering of the Telegram collection menu.
-- ------------------------------------------------------------
ALTER TABLE collections
    ADD COLUMN IF NOT EXISTS last_used_at TIMESTAMPTZ NOT NULL DEFAULT now();

CREATE INDEX IF NOT EXISTS idx_collections_last_used
    ON collections (last_used_at DESC NULLS LAST);

-- Backfill any existing rows so the default 'now()' doesn't staleness-tie.
UPDATE collections SET last_used_at = now() WHERE last_used_at IS NULL;
