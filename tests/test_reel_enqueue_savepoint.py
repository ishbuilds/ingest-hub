"""Regression: a failed reel enqueue must not poison the ingest transaction.

On 2026-10-01 the production database was missing the ``reel_jobs`` table.
``enqueue_reel_job()`` raised inside the open ingest transaction and the
pipeline caught it without rolling back, so every later statement failed
with "current transaction is aborted". The enqueue now runs inside a
savepoint: only the enqueue is rolled back and the ingest continues.
"""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ingest_hub.ingest import pipeline


class FakeConn:
    """Minimal stand-in recording the statements the pipeline issues."""

    def __init__(self):
        self.statements = []

    def execute(self, sql, *args):
        self.statements.append(sql)

    def commit(self):
        self.statements.append("COMMIT")

    def rollback(self):
        self.statements.append("ROLLBACK")

    def close(self):
        pass


def _fake_media():
    return SimpleNamespace(
        code="ABC123",
        media_type=2,
        caption_text="a reel",
        user=SimpleNamespace(username="tester"),
    )


class SavepointTests(unittest.TestCase):
    def test_success_releases_savepoint(self):
        conn = FakeConn()
        with pipeline._savepoint(conn, "sp"):
            pass
        self.assertEqual(conn.statements, ["SAVEPOINT sp", "RELEASE SAVEPOINT sp"])

    def test_error_rolls_back_to_savepoint_and_reraises(self):
        conn = FakeConn()
        with self.assertRaises(RuntimeError):
            with pipeline._savepoint(conn, "sp"):
                raise RuntimeError("boom")
        self.assertEqual(
            conn.statements, ["SAVEPOINT sp", "ROLLBACK TO SAVEPOINT sp"]
        )


class ReelEnqueueFailureTests(unittest.TestCase):
    def _run_pipeline(self, conn):
        with (
            patch.object(pipeline, "get_conn", return_value=conn),
            patch.object(
                pipeline,
                "get_collection",
                return_value={"id": "col-1", "name": "Test", "slug": "test"},
            ),
            patch.object(pipeline, "_job_insert_pending", return_value="job-1"),
            patch.object(pipeline, "_fetch_instagram", return_value=_fake_media()),
            patch.object(pipeline, "upsert_media", return_value=(123, True)),
            patch.object(pipeline, "upsert_resources", return_value=None),
            patch.object(
                pipeline, "build_media_row", return_value={"media_type": 2}
            ),
            patch.object(pipeline, "assign_post", return_value=None),
            patch.object(pipeline, "_job_mark", return_value=None),
            patch.object(pipeline, "rag_configured", return_value=False),
        ):
            return pipeline._ingest_pipeline(
                "https://www.instagram.com/reel/ABC123/",
                dry_run=False,
                source="telegram",
                collection_id="col-1",
            )

    def test_failed_enqueue_keeps_ingest_successful(self):
        """Missing reel_jobs table: ingest must still succeed."""
        conn = FakeConn()
        with patch.object(
            pipeline,
            "enqueue_reel_job",
            side_effect=Exception('relation "reel_jobs" does not exist'),
        ):
            result = self._run_pipeline(conn)
        self.assertTrue(result.ok, result.error)
        self.assertIn("SAVEPOINT reel_enqueue", conn.statements)
        self.assertIn("ROLLBACK TO SAVEPOINT reel_enqueue", conn.statements)

    def test_successful_enqueue_releases_savepoint(self):
        conn = FakeConn()
        with patch.object(pipeline, "enqueue_reel_job", return_value=True):
            result = self._run_pipeline(conn)
        self.assertTrue(result.ok, result.error)
        self.assertIn("SAVEPOINT reel_enqueue", conn.statements)
        self.assertIn("RELEASE SAVEPOINT reel_enqueue", conn.statements)
        self.assertNotIn("ROLLBACK TO SAVEPOINT reel_enqueue", conn.statements)


if __name__ == "__main__":
    unittest.main()
