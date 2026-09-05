-- ============================================================
-- Migration 004 — user-authored notes on saved posts
-- ============================================================
-- Adds a notes TEXT column to saved_posts so users can write
-- personal annotations alongside the Instagram caption.  Notes
-- are added only through the MyBrainHub frontend and are
-- included in the AI chat context for keyword matching.
-- ============================================================

ALTER TABLE saved_posts
    ADD COLUMN IF NOT EXISTS notes TEXT;
