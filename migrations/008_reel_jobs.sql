-- ============================================================
-- Migration 008 — reel video job queue + transcript columns
-- ============================================================
-- Durable DB-backed queue for reel video processing. Enqueuers
-- (Telegram ingest, backfill script) insert 'pending' rows;
-- reel-worker claims them with SELECT ... FOR UPDATE SKIP LOCKED.
--
-- Also adds the transcript columns the RAG indexer already
-- expects (index_saved_post selects caption, transcript):
--   transcript        — plain text, concatenated into embeddings
--   transcript_json   — raw Speechmatics result (speaker labels etc.)
--   transcript_status — pending | done | skipped_no_audio |
--                       skipped_empty | failed
--   transcribed_at    — when the transcript was finalized
-- ============================================================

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

-- One active job per post: re-enqueues are no-ops while a job is
-- pending or being processed. Terminal states may repeat.
CREATE UNIQUE INDEX IF NOT EXISTS reel_jobs_one_active_per_post
    ON reel_jobs (saved_post_pk)
    WHERE status IN ('pending', 'processing');

CREATE INDEX IF NOT EXISTS reel_jobs_status_idx
    ON reel_jobs (status);

ALTER TABLE saved_posts
    ADD COLUMN IF NOT EXISTS transcript        TEXT,
    ADD COLUMN IF NOT EXISTS transcript_json  JSONB,
    ADD COLUMN IF NOT EXISTS transcript_status TEXT NOT NULL DEFAULT 'pending',
    ADD COLUMN IF NOT EXISTS transcribed_at  TIMESTAMPTZ;
