-- ============================================================
-- Migration 003 — permanent media-skip flag
-- ============================================================
-- Adds a media_skipped boolean to saved_posts and
-- saved_post_resources so the media worker can permanently
-- skip posts whose CDN URLs return 403 and whose Instagram
-- refresh also fails (deleted posts, expired URLs, etc).
--
-- The worker sets media_skipped = true when all download
-- attempts fail.  --include-skipped overrides the filter.
-- ============================================================

ALTER TABLE saved_posts
    ADD COLUMN IF NOT EXISTS media_skipped BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE saved_post_resources
    ADD COLUMN IF NOT EXISTS media_skipped BOOLEAN NOT NULL DEFAULT FALSE;

CREATE INDEX IF NOT EXISTS idx_saved_posts_media_skipped
    ON saved_posts (media_skipped)
    WHERE media_skipped = TRUE;

CREATE INDEX IF NOT EXISTS idx_resources_media_skipped
    ON saved_post_resources (media_skipped)
    WHERE media_skipped = TRUE;
