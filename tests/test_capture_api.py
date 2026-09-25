"""HTTP capture regressions for social dry-run propagation and scheduling."""
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from xthread2md.errors import FetchError
from xthread2md.models import Author, Thread, Tweet

from ig_saves_manager.capture.api import http_ingest


def _make_tweet(tid, text, position):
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
    tweets = [_make_tweet(f"post_{i}", f"Part {i} text", i) for i in range(n)]
    return Thread(tweets=tweets, source_url="https://www.threads.com/@tester/post/code0")


class FakeCursor:
    def __init__(self):
        self.calls = []
        self._fetch_result = (False,)

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def fetchone(self):
        return self._fetch_result

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeConn:
    def __init__(self):
        self.cursors = []
        self.commits = 0

    def cursor(self):
        cursor = FakeCursor()
        self.cursors.append(cursor)
        return cursor

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


class HttpSocialIngestTests(unittest.TestCase):
    def setUp(self):
        self.fake_conn = FakeConn()
        self.scheduled = []
        self.app = Starlette(routes=[Route("/v1/ingest", http_ingest, methods=["POST"])])
        self.client = TestClient(self.app)

        self.fetch_patch = patch(
            "ig_saves_manager.ingest.social.fetch_thread",
            return_value=_make_thread(3),
        )
        self.mock_fetch_thread = self.fetch_patch.start()
        self._patches = [
            patch("ig_saves_manager.capture.api.INGEST_TOKEN", "test-token"),
            patch("ig_saves_manager.ingest.social.get_conn", return_value=self.fake_conn),
            patch("ig_saves_manager.ingest.social.insert_pending", return_value="fake-job-id"),
            patch("ig_saves_manager.ingest.social.mark"),
            patch("ig_saves_manager.ingest.social.index_social_post"),
            patch("ig_saves_manager.ingest.social.rag_configured", return_value=False),
            patch("ig_saves_manager.ingest.social.thread_to_markdown", return_value="# Fake markdown"),
            patch(
                "ig_saves_manager.capture.api.schedule_social_media",
                side_effect=lambda result: self.scheduled.append(result),
            ),
            patch("ig_saves_manager.ingest.social.time.sleep", return_value=None),
        ]
        for patcher in self._patches:
            patcher.start()

    def tearDown(self):
        self.client.close()
        self.fetch_patch.stop()
        for patcher in self._patches:
            patcher.stop()

    def _post(self, body):
        return self.client.post(
            "/v1/ingest",
            json=body,
            headers={"Authorization": "Bearer test-token"},
        )

    def test_live_social_success_reports_dry_run_false_and_schedules_once(self):
        response = self._post({"url": "https://www.threads.com/@tester/post/code0"})

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        self.assertFalse(response.json()["dry_run"])
        self.assertEqual(len(self.scheduled), 1)
        self.assertFalse(self.scheduled[0].dry_run)

    def test_social_dry_run_reports_true_and_does_not_schedule(self):
        response = self._post(
            {
                "url": "https://www.threads.com/@tester/post/code0",
                "dry_run": True,
            }
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        self.assertTrue(response.json()["dry_run"])
        self.assertEqual(self.scheduled, [])

    def test_failed_social_ingest_does_not_schedule(self):
        self.mock_fetch_thread.side_effect = [
            FetchError("provider down"),
            FetchError("still down"),
        ]

        response = self._post({"url": "https://www.threads.com/@tester/post/code0"})

        self.assertEqual(response.status_code, 502)
        self.assertFalse(response.json()["ok"])
        self.assertEqual(self.scheduled, [])


if __name__ == "__main__":
    unittest.main()
