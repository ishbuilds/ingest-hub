"""Tests for backfill_reels.py.

The LIKE pattern for placeholder keys contains a literal `%`, which psycopg
treats as a placeholder prefix. It must be escaped as `%%`, otherwise every
run fails with `psycopg.ProgrammingError` before enqueueing anything.
"""
import unittest

import backfill_reels


class FakeCursor:
    def __init__(self, rows=()):
        self._rows = list(rows)
        self.statements = []

    def execute(self, sql, params=None):
        self.statements.append((sql, params))

    def fetchall(self):
        return self._rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeConn:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor

    def close(self):
        pass


class FindReelsNeedingBackfillTests(unittest.TestCase):
    def test_like_pattern_escapes_percent_for_psycopg(self):
        cur = FakeCursor(rows=[])
        conn = FakeConn(cur)

        reels = backfill_reels.find_reels_needing_video_backfill(conn)

        self.assertEqual(reels, [])
        sql, _params = cur.statements[0]
        # A bare % would make psycopg raise ProgrammingError; %% is a literal %.
        self.assertIn("LIKE '%%.placeholder.json'", sql)
        self.assertNotIn("LIKE '%.placeholder.json'", sql.replace("%%", ""))

    def test_limit_is_applied_as_query_param(self):
        cur = FakeCursor(rows=[])
        conn = FakeConn(cur)

        backfill_reels.find_reels_needing_video_backfill(conn, limit=100)

        sql, params = cur.statements[0]
        self.assertIn("LIMIT %s", sql)
        self.assertEqual(params, [100])

    def test_no_limit_clause_by_default(self):
        cur = FakeCursor(rows=[])
        conn = FakeConn(cur)

        backfill_reels.find_reels_needing_video_backfill(conn)

        sql, params = cur.statements[0]
        self.assertNotIn("LIMIT", sql)
        self.assertEqual(params, [])

    def test_collection_filter_joins_and_matches_case_insensitively(self):
        cur = FakeCursor(rows=[])
        conn = FakeConn(cur)

        backfill_reels.find_reels_needing_video_backfill(
            conn, collection_name="Cooking"
        )

        sql, params = cur.statements[0]
        self.assertIn("JOIN saved_post_collections", sql)
        self.assertIn("JOIN collections", sql)
        self.assertIn("lower(c.name) = lower(%s)", sql)
        self.assertEqual(params, ["Cooking"])

    def test_collection_and_limit_combine(self):
        cur = FakeCursor(rows=[])
        conn = FakeConn(cur)

        backfill_reels.find_reels_needing_video_backfill(
            conn, limit=100, collection_name="Cooking"
        )

        sql, params = cur.statements[0]
        self.assertIn("lower(c.name) = lower(%s)", sql)
        self.assertIn("LIMIT %s", sql)
        self.assertEqual(params, ["Cooking", 100])

    def test_no_collection_filter_by_default(self):
        cur = FakeCursor(rows=[])
        conn = FakeConn(cur)

        backfill_reels.find_reels_needing_video_backfill(conn)

        sql, _params = cur.statements[0]
        self.assertNotIn("saved_post_collections", sql)

    def test_excludes_failed_active_and_skipped_jobs_by_default(self):
        cur = FakeCursor(rows=[])
        conn = FakeConn(cur)

        backfill_reels.find_reels_needing_video_backfill(conn)

        sql, params = cur.statements[0]
        self.assertIn("NOT EXISTS", sql)
        self.assertIn("FROM reel_jobs rj", sql)
        self.assertIn("('pending', 'processing', 'failed', 'skipped')", sql)
        self.assertEqual(params, [])

    def test_include_failed_retries_failed_but_skips_active_and_skipped(self):
        cur = FakeCursor(rows=[])
        conn = FakeConn(cur)

        backfill_reels.find_reels_needing_video_backfill(
            conn, limit=20, include_failed=True
        )

        sql, params = cur.statements[0]
        self.assertIn("NOT EXISTS", sql)
        self.assertIn("('pending', 'processing', 'skipped')", sql)
        self.assertNotIn("'failed'", sql)
        self.assertEqual(params, [20])

    def test_list_collection_names(self):
        cur = FakeCursor(rows=[("Inbox",), ("Cooking",)])
        conn = FakeConn(cur)

        names = backfill_reels.list_collection_names(conn)

        self.assertEqual(names, ["Inbox", "Cooking"])


if __name__ == "__main__":
    unittest.main()
