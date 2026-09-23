-- ============================================================
-- Migration 005 — X / Threads social posts + shared RAG chunks
-- ============================================================
-- Extends the archive beyond Instagram reels to X (twitter/x.com)
-- and Threads posts, fetched via the vendored xthread2md module.
--
-- Design follows the saved_posts conventions:
--   * one row per post (each Tweet in a thread gets its own row)
--   * stable identity + idempotent upsert (ON CONFLICT)
--   * created_at = when the original post was published
--     first_seen_at = when WE first ingested it (default now())
--   * child posts link back to their thread root
-- Social rows live in their own table, separate from saved_posts,
-- the same way reels are isolated from carousel resources.
--
-- The RAG layer is shared: post_chunks holds embedded chunks for
-- BOTH saved_posts (reels) and social_posts, so one retrieval path
-- serves the chat over the whole archive. pgvector is required.
--
-- Embedding dimension is 1536 (OpenAI text-embedding-3-small).
-- If you switch to an Ollama model with a different dimension,
-- change vector(1536) below and EMBEDDING_DIMENSIONS to match.
-- ============================================================

CREATE EXTENSION IF NOT EXISTS vector;

-- ------------------------------------------------------------
-- social_posts
-- One row per X / Threads post. A multi-part thread is exploded:
-- the root post has position_in_thread = 0, its continuations 1..N.
-- Dedup key: (platform, post_id) — stable per provider.
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS social_posts (
    -- Identity
    platform            TEXT        NOT NULL CHECK (platform IN ('x', 'threads')),
    post_id             TEXT        NOT NULL,                -- provider's stable post id (Tweet.id)
    post_url            TEXT        NOT NULL,                -- canonical post URL
    thread_root_id      TEXT        NOT NULL,               -- root post id (== post_id for a root)
    position_in_thread  INTEGER     NOT NULL DEFAULT 0,     -- 0-indexed, root-first

    -- Author
    author_name         TEXT,
    author_handle       TEXT        NOT NULL,               -- screen_name
    author_profile_url  TEXT,
    author_verified     BOOLEAN     NOT NULL DEFAULT FALSE,
    author_avatar_url   TEXT,

    -- Content
    created_at          TIMESTAMPTZ,                         -- when the original post was published
    first_seen_at       TIMESTAMPTZ NOT NULL DEFAULT now(),  -- when WE first ingested it
    text                TEXT,                                -- post text, already Markdown (linkified)
    lang                TEXT,

    -- Engagement
    likes               BIGINT      NOT NULL DEFAULT 0,
    reposts             BIGINT      NOT NULL DEFAULT 0,
    replies             BIGINT      NOT NULL DEFAULT 0,
    views               BIGINT      NOT NULL DEFAULT 0,

    -- Media + quoted post (structured, from Tweet.to_dict())
    media               JSONB       NOT NULL DEFAULT '[]'::jsonb,
    quote               JSONB,

    -- Provenance + full document for chunking
    source_url          TEXT        NOT NULL,                -- the URL the user submitted
    markdown_doc        TEXT,                                -- convert_url() rendered thread document

    -- RAG state
    embedded_at         TIMESTAMPTZ,                         -- when text was chunked + embedded

    -- Full structured payload (Tweet.to_dict()), never lose data
    raw_json            JSONB       NOT NULL,

    PRIMARY KEY (platform, post_id)
);

CREATE INDEX IF NOT EXISTS idx_social_posts_created_at
    ON social_posts (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_social_posts_first_seen_at
    ON social_posts (first_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_social_posts_thread_root
    ON social_posts (platform, thread_root_id);
CREATE INDEX IF NOT EXISTS idx_social_posts_author
    ON social_posts (author_handle);
CREATE INDEX IF NOT EXISTS idx_social_posts_raw_json
    ON social_posts USING gin (raw_json);

-- ------------------------------------------------------------
-- post_chunks
-- Shared chunk + embedding store for the RAG chat.
-- Covers saved_posts (reels: caption + transcript) and
-- social_posts (X/Threads: per-post markdown text).
-- One retrieval query (cosine similarity) serves both.
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS post_chunks (
    id              BIGSERIAL    PRIMARY KEY,
    source_table    TEXT         NOT NULL CHECK (source_table IN ('saved_posts', 'social_posts')),
    source_ref      TEXT         NOT NULL,            -- pk (saved_posts) or 'platform:post_id' (social_posts)
    source_url      TEXT         NOT NULL,            -- original post URL for citations
    position        INTEGER      NOT NULL,            -- chunk order within the source
    content         TEXT         NOT NULL,            -- the chunk text passed to the LLM
    meta            JSONB        NOT NULL DEFAULT '{}'::jsonb,  -- author/handle/platform/media_type for citations
    embedding       vector(1536),
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),

    UNIQUE (source_table, source_ref, position)
);

-- Approximate nearest-neighbour index for fast cosine similarity.
CREATE INDEX IF NOT EXISTS idx_post_chunks_embedding
    ON post_chunks USING hnsw (embedding vector_cosine_ops);

CREATE INDEX IF NOT EXISTS idx_post_chunks_source
    ON post_chunks (source_table, source_ref);

-- ------------------------------------------------------------
-- ingest_jobs: record social ingest outcomes
-- ------------------------------------------------------------
ALTER TABLE ingest_jobs
    ADD COLUMN IF NOT EXISTS result_platform TEXT,
    ADD COLUMN IF NOT EXISTS result_post_id  TEXT;
