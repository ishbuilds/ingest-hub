"""Regression tests for multi-part Threads/X thread ingestion.

Ensures every Tweet in thread.tweets is persisted as its own row with
the correct position_in_thread and thread_root_id linkage.  Guards
against a regression where only the root post was stored.
"""
import threading
import unittest
from datetime import datetime, timezone
from unittest.mock import patch, MagicMock

from xthread2md.models import Author, MediaItem, Thread, Tweet


def _make_tweet(tid, text, position):
    """Build a minimal Tweet for testing."""
    return Tweet(
        id=tid,
        url=f"https://www.threads.com/@tester/post/code{position}",
        author=Author(
            name="Test Author",
            screen_name="tester",
            avatar_url=None,
            verified=False,
            platform="threads",
        ),
        created_at=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
        text=text,
        media=[],
        likes=10 * position,
        reposts=position,
        replies=0,
        views=100 * position,
        lang="en",
        quote=None,
    )


def _make_thread(n=3):
    """Build a Thread with n posts, root-first."""
    tweets = [_make_tweet(f"post_{i}", f"Part {i} text", i) for i in range(n)]
    return Thread(tweets=tweets, source_url="https://www.threads.com/@tester/post/code0")


class FakeCursor:
    """Records every execute() call so tests can inspect upserts."""

    def __init__(self):
        self.calls = []  # list of (sql, params)
        self._fetch_result = (False,)  # (xmax = 0) → False = updated, not inserted

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def fetchone(self):
        return self._fetch_result

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeConn:
    """Minimal connection that records commits and tracks cursor calls."""

    def __init__(self):
        self.cursors = []
        self.commits = 0

    def cursor(self):
        c = FakeCursor()
        self.cursors.append(c)
        return c

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


class MultiPartThreadsIngestTests(unittest.TestCase):
    """Verify all parts of a multi-post thread are stored, not just the root."""

    def setUp(self):
        self.fake_conn = FakeConn()

        self._patches = [
            patch("ig_saves_manager.ingest.social.fetch_thread", return_value=_make_thread(3)),
            patch("ig_saves_manager.ingest.social.get_conn", return_value=self.fake_conn),
            patch("ig_saves_manager.ingest.social.insert_pending", return_value="fake-job-id"),
            patch("ig_saves_manager.ingest.social.mark"),
            patch("ig_saves_manager.ingest.social.index_social_post"),
            patch("ig_saves_manager.ingest.social.rag_configured", return_value=False),
            patch("ig_saves_manager.ingest.social.thread_to_markdown", return_value="# Fake markdown"),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()

    def test_all_parts_are_upserted(self):
        """All 3 tweets must produce an upsert call — not just the root."""
        from ig_saves_manager.ingest.social import ingest_social_url

        result = ingest_social_url(
            "https://www.threads.com/@tester/post/code0",
            source="test",
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.post_count, 3)

        # Count INSERT INTO social_posts calls (upserts).
        upsert_calls = [
            c for c in self.fake_conn.cursors
            if c.calls and "INSERT INTO social_posts" in c.calls[0][0]
        ]
        self.assertEqual(
            len(upsert_calls), 3,
            f"Expected 3 upsert calls, got {len(upsert_calls)}",
        )

    def test_positions_are_correct(self):
        """Each part must have position_in_thread = 0, 1, 2 respectively."""
        from ig_saves_manager.ingest.social import ingest_social_url

        ingest_social_url("https://www.threads.com/@tester/post/code0", source="test")

        upsert_calls = [
            c for c in self.fake_conn.cursors
            if c.calls and "INSERT INTO social_posts" in c.calls[0][0]
        ]

        positions = []
        post_ids = []
        for c in upsert_calls:
            params = c.calls[0][1]
            # params layout: platform, post_id, post_url, thread_root_id, position, ...
            positions.append(params[4])
            post_ids.append(params[1])

        self.assertEqual(positions, [0, 1, 2])
        self.assertEqual(post_ids, ["post_0", "post_1", "post_2"])

    def test_all_parts_share_same_root_id(self):
        """Every part's thread_root_id must equal the root post's id."""
        from ig_saves_manager.ingest.social import ingest_social_url

        ingest_social_url("https://www.threads.com/@tester/post/code0", source="test")

        upsert_calls = [
            c for c in self.fake_conn.cursors
            if c.calls and "INSERT INTO social_posts" in c.calls[0][0]
        ]

        root_ids = {c.calls[0][1][3] for c in upsert_calls}
        self.assertEqual(len(root_ids), 1, "All parts must share one thread_root_id")
        self.assertEqual(root_ids.pop(), "post_0", "Root id must be the first tweet's id")

    def test_each_part_has_unique_post_id(self):
        """No two parts should share the same post_id (dedupe key)."""
        from ig_saves_manager.ingest.social import ingest_social_url

        ingest_social_url("https://www.threads.com/@tester/post/code0", source="test")

        upsert_calls = [
            c for c in self.fake_conn.cursors
            if c.calls and "INSERT INTO social_posts" in c.calls[0][0]
        ]

        post_ids = [c.calls[0][1][1] for c in upsert_calls]
        self.assertEqual(len(post_ids), len(set(post_ids)), "Duplicate post_ids found")

    def test_idempotent_reingest_does_not_duplicate(self):
        """Re-ingesting the same URL should upsert the same 3 posts, not add new ones."""
        from ig_saves_manager.ingest.social import ingest_social_url

        # First ingest
        r1 = ingest_social_url("https://www.threads.com/@tester/post/code0", source="test")
        first_count = len([
            c for c in self.fake_conn.cursors
            if c.calls and "INSERT INTO social_posts" in c.calls[0][0]
        ])

        # Reset cursors for second ingest
        self.fake_conn.cursors.clear()

        # Second ingest (same URL)
        r2 = ingest_social_url("https://www.threads.com/@tester/post/code0", source="test")
        second_count = len([
            c for c in self.fake_conn.cursors
            if c.calls and "INSERT INTO social_posts" in c.calls[0][0]
        ])

        self.assertEqual(first_count, 3)
        self.assertEqual(second_count, 3, "Re-ingest should produce same number of upserts")
        self.assertTrue(r2.already_existed, "Re-ingest should report already_existed=True")
        self.assertFalse(r2.dry_run)

    def test_success_result_preserves_dry_run_true(self):
        """A successful dry-run must report dry_run=True on the result."""
        from ig_saves_manager.ingest.social import ingest_social_url

        result = ingest_social_url(
            "https://www.threads.com/@tester/post/code0",
            source="test",
            dry_run=True,
        )

        self.assertTrue(result.ok)
        self.assertTrue(result.dry_run)
        self.assertIsNone(result.job_id)

    def test_success_result_preserves_dry_run_false(self):
        """A live successful ingest must report dry_run=False on the result."""
        from ig_saves_manager.ingest.social import ingest_social_url

        result = ingest_social_url(
            "https://www.threads.com/@tester/post/code0",
            source="test",
            dry_run=False,
        )

        self.assertTrue(result.ok)
        self.assertFalse(result.dry_run)
        self.assertEqual(result.job_id, "fake-job-id")

    def test_upsert_preserves_embedded_at_on_unchanged_content(self):
        """The upsert SQL must use CASE/IS DISTINCT FROM to preserve embedded_at
        when text or markdown_doc is unchanged, rather than unconditionally
        clearing it."""
        from ig_saves_manager.ingest.social import ingest_social_url

        ingest_social_url("https://www.threads.com/@tester/post/code0", source="test")

        upsert_calls = [
            c for c in self.fake_conn.cursors
            if c.calls and "INSERT INTO social_posts" in c.calls[0][0]
        ]
        self.assertGreaterEqual(len(upsert_calls), 1)
        sql = upsert_calls[0].calls[0][0]
        self.assertIn("IS DISTINCT FROM", sql,
                       "Upsert must compare content with IS DISTINCT FROM")
        self.assertIn("embedded_at", sql,
                       "Upsert must reference embedded_at in the CASE expression")
        self.assertNotIn("embedded_at        = NULL", sql,
                         "Upsert must not unconditionally clear embedded_at")

    def test_five_part_thread(self):
        """A 5-part thread should produce exactly 5 upserts."""
        from ig_saves_manager.ingest.social import ingest_social_url

        # Override the mock to return 5 tweets.
        # Replace the patch in self._patches so tearDown cleans up the new one.
        self._patches[0].stop()
        p = patch("ig_saves_manager.ingest.social.fetch_thread", return_value=_make_thread(5))
        p.start()
        self._patches[0] = p

        result = ingest_social_url("https://www.threads.com/@tester/post/code0", source="test")
        self.assertTrue(result.ok)
        self.assertEqual(result.post_count, 5)

        upsert_calls = [
            c for c in self.fake_conn.cursors
            if c.calls and "INSERT INTO social_posts" in c.calls[0][0]
        ]
        self.assertEqual(len(upsert_calls), 5)

        positions = [c.calls[0][1][4] for c in upsert_calls]
        self.assertEqual(positions, [0, 1, 2, 3, 4])


class PacingTests(unittest.TestCase):
    """Verify _pace() enforces the minimum gap and is thread-safe."""

    def test_pace_sleeps_when_too_soon(self):
        """_pace should call time.sleep when called within the gap window."""
        from ig_saves_manager.ingest import social

        # Set the last fetch timestamp close to the mocked "now" so the gap
        # is smaller than _MIN_FETCH_GAP.
        social._last_fetch_ts = 100.0
        timestamps = iter([100.1, 100.1])
        sleeps = []
        with patch.object(social.time, "monotonic", side_effect=lambda: next(timestamps)):
            with patch.object(social.time, "sleep", side_effect=lambda s: sleeps.append(s)):
                social._pace()
        # gap = 1.5 - (100.1 - 100.0) = 1.4 → should sleep 1.4
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 1.4, places=1)

    def test_pace_no_sleep_when_gap_exceeded(self):
        """_pace should not sleep when enough time has elapsed."""
        from ig_saves_manager.ingest import social

        social._last_fetch_ts = 100.0
        timestamps = iter([102.0, 102.0])
        sleeps = []
        with patch.object(social.time, "monotonic", side_effect=lambda: next(timestamps)):
            with patch.object(social.time, "sleep", side_effect=lambda s: sleeps.append(s)):
                social._pace()
        self.assertEqual(sleeps, [])

    def test_pace_lock_exists(self):
        """The pacing lock must be a threading.Lock to serialize concurrent calls."""
        from ig_saves_manager.ingest import social
        self.assertIsInstance(social._pace_lock, type(threading.Lock()))


if __name__ == "__main__":
    unittest.main()
