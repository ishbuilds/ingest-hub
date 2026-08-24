-- ============================================================
-- Migration 002 — dedicated object-storage key columns
-- ============================================================
-- Adds storage_bucket, storage_thumbnail_key, storage_video_key to
-- saved_posts and saved_post_resources so every row carries an
-- unambiguous pointer to its object in MinIO/S3/R2.
--
-- The three-column design means a bucket rename later is a single
-- UPDATE … SET storage_bucket = 'new-name' — no object keys change.
--
-- Back-fills from local_thumbnail_path / local_video_path, which the
-- media worker previously used to store MinIO keys.
-- ============================================================

ALTER TABLE saved_posts
    ADD COLUMN IF NOT EXISTS storage_bucket        TEXT,
    ADD COLUMN IF NOT EXISTS storage_thumbnail_key TEXT,
    ADD COLUMN IF NOT EXISTS storage_video_key     TEXT;

CREATE INDEX IF NOT EXISTS idx_saved_posts_storage_thumb
    ON saved_posts (storage_thumbnail_key)
    WHERE storage_thumbnail_key IS NOT NULL;

ALTER TABLE saved_post_resources
    ADD COLUMN IF NOT EXISTS storage_bucket        TEXT,
    ADD COLUMN IF NOT EXISTS storage_thumbnail_key TEXT,
    ADD COLUMN IF NOT EXISTS storage_video_key     TEXT;

CREATE INDEX IF NOT EXISTS idx_resources_storage_thumb
    ON saved_post_resources (storage_thumbnail_key)
    WHERE storage_thumbnail_key IS NOT NULL;

-- Back-fill from previous local_*_path columns (which held MinIO keys)
UPDATE saved_posts
SET
    storage_thumbnail_key = local_thumbnail_path,
    storage_video_key     = local_video_path,
    storage_bucket        = current_setting('app.minio_bucket', TRUE)
WHERE (local_thumbnail_path IS NOT NULL OR local_video_path IS NOT NULL)
  AND storage_thumbnail_key IS NULL
  AND storage_video_key     IS NULL;

UPDATE saved_post_resources
SET
    storage_thumbnail_key = local_thumbnail_path,
    storage_video_key     = local_video_path,
    storage_bucket        = current_setting('app.minio_bucket', TRUE)
WHERE (local_thumbnail_path IS NOT NULL OR local_video_path IS NOT NULL)
  AND storage_thumbnail_key IS NULL
  AND storage_video_key     IS NULL;
