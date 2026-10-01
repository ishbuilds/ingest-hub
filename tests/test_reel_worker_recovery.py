"""Tests for reel worker stale-job recovery and the queue status report.

A worker killed mid-download (SIGKILL after the stop grace period, OOM,
host reboot) leaves its job in 'processing'. The claim loop only selects
'pending' rows, so without startup recovery those jobs would never run.
"""
import unittest

from ingest_hub.media import reel_worker
import reel_queue_status


class FakeCursor:
    def __init__(self, rowcount=0, rows=()):
        self.rowcount = rowcount
        self._rows = list(rows)
        self.statements = []

    def execute(self, sql, params=None):
        self.statements.append((sql, params))

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeConn:
    def __init__(self, cursor):
        self._cursor = cursor
        self.commits = 0

    def cursor(self):
        return self._cursor

    def commit(self):
        self.commits += 1

    def close(self):
        pass


class RecoverStaleProcessingTests(unittest.TestCase):
    def test_resets_processing_to_pending_and_commits(self):
        cur = FakeCursor(rowcount=3)
        conn = FakeConn(cur)
        recovered = reel_worker._recover_stale_processing(conn)
        self.assertEqual(recovered, 3)
        self.assertEqual(conn.commits, 1)
        sql, _params = cur.statements[0]
        self.assertIn("SET status = 'pending'", sql)
        self.assertIn("WHERE status = 'processing'", sql)

    def test_zero_when_nothing_stale(self):
        cur = FakeCursor(rowcount=0)
        conn = FakeConn(cur)
        self.assertEqual(reel_worker._recover_stale_processing(conn), 0)
        self.assertEqual(conn.commits, 1)


class QueueStatusTests(unittest.TestCase):
    def test_status_counts_zero_fill_missing_statuses(self):
        cur = FakeCursor(rows=[("done", 7), ("failed", 2)])
        counts = reel_queue_status.get_status_counts(FakeConn(cur))
        self.assertEqual(counts["done"], 7)
        self.assertEqual(counts["failed"], 2)
        self.assertEqual(counts["pending"], 0)
        self.assertEqual(counts["processing"], 0)
        self.assertEqual(counts["skipped"], 0)

    def test_recent_failures_passes_limit(self):
        rows = [(1, 111, 5, "boom", "2026-10-01")]
        cur = FakeCursor(rows=rows)
        failures = reel_queue_status.get_recent_failures(FakeConn(cur), limit=4)
        self.assertEqual(failures, rows)
        _sql, params = cur.statements[0]
        self.assertEqual(params, (4,))

    def test_oldest_pending_none_when_drained(self):
        cur = FakeCursor(rows=[])
        self.assertIsNone(reel_queue_status.get_oldest_pending(FakeConn(cur)))


if __name__ == "__main__":
    unittest.main()
