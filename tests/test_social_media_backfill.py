"""Backfill enumeration: threads with photos missing storage_key are found,
threads whose photos are all keyed (or have no photos) are skipped.

Hermetic: fake cursor, no DB.
"""
import unittest

from ingest_hub.media import social_worker


class FakeCursor:
    def __init__(self, rows):
        self._rows = rows
        self.seen_sql = None
        self.seen_params = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.seen_sql = sql
        self.seen_params = params

    def fetchall(self):
        return self._rows


class FakeConn:
    def __init__(self, rows):
        self._cursor = FakeCursor(rows)

    def cursor(self):
        return self._cursor


class BackfillEnumerationTest(unittest.TestCase):
    def test_returns_platform_and_thread(self):
        conn = FakeConn([("x", "111"), ("threads", "222")])
        result = social_worker.find_threads_needing_media_backfill(conn)
        self.assertEqual(result, [("x", "111"), ("threads", "222")])

    def test_empty_when_nothing_needs_work(self):
        conn = FakeConn([])
        self.assertEqual(social_worker.find_threads_needing_media_backfill(conn), [])

    def test_query_filters_on_missing_storage_key(self):
        conn = FakeConn([])
        social_worker.find_threads_needing_media_backfill(conn)
        sql = conn._cursor.seen_sql
        self.assertIn("storage_key", sql)
        self.assertIn("social_posts", sql)
        self.assertIn("DISTINCT", sql)
        self.assertIn("'photo'", sql)


if __name__ == "__main__":
    unittest.main()
