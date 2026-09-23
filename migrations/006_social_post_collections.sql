-- ============================================================
-- Migration 006 — Social post collections (shared with reels)
-- ============================================================
-- Extends the existing collections system to social_posts (X +
-- Threads) so that IG reels and social posts share the same
-- collection names and categorization flow.
--
-- Mirrors the saved_post_collections junction table but uses
-- (platform, post_id) as the post reference instead of post_pk,
-- matching social_posts' composite primary key.
--
-- This enables:
--   * GET /posts?collection_id=...  (filter by collection)
--   * POST /posts/{platform}/{post_id}/collections (assign)
--   * AI categorization (source='llm_auto')
-- ============================================================

CREATE TABLE IF NOT EXISTS social_post_collections (
    platform       TEXT        NOT NULL,
    post_id        TEXT        NOT NULL,
    collection_id  UUID        NOT NULL REFERENCES collections (id) ON DELETE CASCADE,
    added_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    source         TEXT        NOT NULL,  -- manual | llm_auto | api
    PRIMARY KEY (platform, post_id, collection_id),
    FOREIGN KEY (platform, post_id) REFERENCES social_posts (platform, post_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_socpc_collection
    ON social_post_collections (collection_id);
