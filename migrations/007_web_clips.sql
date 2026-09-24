-- ============================================================
-- Migration 007 — web_clips table for full-article web clippings
-- ============================================================
-- Stores full article content extracted from arbitrary web URLs
-- (blog posts, news, documentation) via trafilatura + html2text.
--
-- Separate from social_posts (X/Threads) because web clips have
-- different metadata (title, site_name, excerpt, raw_html) and no
-- engagement metrics.  RAG chunks go into the shared post_chunks
-- table with source_table = 'web_clips'.
--
-- Collections are managed through web_clip_collections, mirroring
-- social_post_collections and saved_post_collections.
-- ============================================================

-- ── web_clips ──────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS web_clips (
    id                TEXT        PRIMARY KEY,             -- SHA-256(url)[:16]
    url               TEXT        NOT NULL,                -- original URL the user submitted
    canonical_url     TEXT,                                 -- resolved canonical URL
    title             TEXT        NOT NULL,
    author            TEXT,
    site_name         TEXT,                                 -- e.g. "The New York Times"
    domain            TEXT        NOT NULL,                -- e.g. "nytimes.com"
    published_date    TIMESTAMPTZ,                          -- article publish date
    excerpt           TEXT,                                 -- first ~200 chars
    content_markdown  TEXT,                                 -- extracted Markdown (for RAG + display)
    content_html      TEXT,                                 -- original extracted HTML
    images            JSONB       NOT NULL DEFAULT '[]'::jsonb, -- [{url, alt, caption}]
    favicon_url       TEXT,
    source_type       TEXT        NOT NULL DEFAULT 'article',   -- article | video | social
    language          TEXT,
    clipped_at        TIMESTAMPTZ NOT NULL DEFAULT now(),  -- when WE clipped it
    embedded_at       TIMESTAMPTZ,                          -- when RAG chunks were embedded
    raw_html          TEXT                                  -- full page HTML (for re-extraction)
);

CREATE INDEX IF NOT EXISTS idx_web_clips_clipped_at
    ON web_clips (clipped_at DESC);
CREATE INDEX IF NOT EXISTS idx_web_clips_domain
    ON web_clips (domain);
CREATE INDEX IF NOT EXISTS idx_web_clips_site_name
    ON web_clips (site_name);
CREATE UNIQUE INDEX IF NOT EXISTS idx_web_clips_url
    ON web_clips (url);

-- ── post_chunks: allow 'web_clips' as a source ────────────────
ALTER TABLE post_chunks
    DROP CONSTRAINT IF EXISTS post_chunks_source_table_check;

ALTER TABLE post_chunks
    ADD CONSTRAINT post_chunks_source_table_check
    CHECK (source_table IN ('saved_posts', 'social_posts', 'web_clips'));

-- ── web_clip_collections: shared collections for web clips ─────
CREATE TABLE IF NOT EXISTS web_clip_collections (
    web_clip_id    TEXT        NOT NULL,
    collection_id  UUID        NOT NULL,
    source         TEXT        NOT NULL DEFAULT 'manual',  -- manual | llm_auto
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (web_clip_id, collection_id),
    FOREIGN KEY (collection_id) REFERENCES collections(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_web_clip_collections_clip
    ON web_clip_collections (web_clip_id);
CREATE INDEX IF NOT EXISTS idx_web_clip_collections_collection
    ON web_clip_collections (collection_id);

-- ── ingest_jobs: record web clip outcomes ─────────────────────
ALTER TABLE ingest_jobs
    ADD COLUMN IF NOT EXISTS result_web_clip_id TEXT;
