"""Tests for the reel video archival worker: queue claim, download, upload."""
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from ingest_hub.media import reel_worker
from ingest_hub.media.download import (
    VideoTooLargeError,
    download_video_bytes,
    guess_video_ext,
)


def _mock_conn(fetchone_result=None):
    conn = MagicMock()
    cur = MagicMock()
    cur.__enter__.return_value = cur
    cur.__exit__.return_value = False
    cur.fetchone.return_value = fetchone_result
    conn.cursor.return_value = cur
    return conn, cur


class EnqueueTests(unittest.TestCase):
    def test_enqueue_uses_on_conflict_do_nothing(self):
        conn, cur = _mock_conn()
        cur.rowcount = 1
        self.assertTrue(reel_worker.enqueue_reel_job(conn, 123))
        sql = cur.execute.call_args.args[0]
        self.assertIn("ON CONFLICT", sql)
        self.assertIn("DO NOTHING", sql)
        self.assertIn("reel_jobs", sql)

    def test_enqueue_returns_false_when_already_queued(self):
        conn, cur = _mock_conn()
        cur.rowcount = 0
        self.assertFalse(reel_worker.enqueue_reel_job(conn, 123))


class ClaimTests(unittest.TestCase):
    def test_claim_returns_none_when_queue_empty(self):
        conn, cur = _mock_conn(fetchone_result=None)
        self.assertIsNone(reel_worker._claim_job(conn))
        sql = cur.execute.call_args.args[0]
        self.assertIn("SKIP LOCKED", sql)

    def test_claim_marks_processing(self):
        conn, cur = _mock_conn(fetchone_result=(7, 42, 0))
        job = reel_worker._claim_job(conn)
        self.assertEqual(job, {"id": 7, "saved_post_pk": 42, "attempts": 1})
        update_sql = cur.execute.call_args_list[1].args[0]
        self.assertIn("'processing'", update_sql)
        conn.commit.assert_called()


class PlaceholderTests(unittest.TestCase):
    def test_placeholder_detection(self):
        self.assertTrue(
            reel_worker._is_placeholder_key("posts/1/video.placeholder.json")
        )
        self.assertFalse(reel_worker._is_placeholder_key("posts/1/video.mp4"))
        self.assertFalse(reel_worker._is_placeholder_key(None))
        self.assertFalse(reel_worker._is_placeholder_key(""))


class ProcessTests(unittest.TestCase):
    def test_non_reel_is_skipped(self):
        conn, _ = _mock_conn(fetchone_result=(1, "abc", 1, "http://x", None))
        self.assertEqual(
            reel_worker.process_reel_job(conn, {"id": 1, "saved_post_pk": 1}),
            "skipped",
        )

    def test_already_archived_is_done(self):
        conn, _ = _mock_conn(
            fetchone_result=(1, "abc", 2, "http://x", "posts/1/video.mp4")
        )
        with patch(
            "ingest_hub.media.reel_worker.download_video_public_first"
        ) as dl:
            result = reel_worker.process_reel_job(
                conn, {"id": 1, "saved_post_pk": 1}
            )
        self.assertEqual(result, "done")
        dl.assert_not_called()

    def test_happy_path_uploads_and_cleans_placeholder(self):
        conn, cur = _mock_conn(
            fetchone_result=(1, "abc", 2, "http://cdn/v.mp4",
                             "posts/1/video.placeholder.json")
        )
        with patch(
            "ingest_hub.media.reel_worker.download_video_public_first",
            return_value=(b"videobytes", "video/mp4"),
        ), patch(
            "ingest_hub.media.reel_worker.get_minio_client"
        ), patch(
            "ingest_hub.media.reel_worker.ensure_bucket"
        ), patch(
            "ingest_hub.media.reel_worker.object_exists", return_value=False
        ) as exists, patch(
            "ingest_hub.media.reel_worker.upload_bytes"
        ) as upload, patch(
            "ingest_hub.media.reel_worker.delete_object"
        ) as delete:
            result = reel_worker.process_reel_job(
                conn, {"id": 1, "saved_post_pk": 1}
            )
        self.assertEqual(result, "done")
        upload_key = upload.call_args.args[2]
        self.assertEqual(upload_key, "posts/1/video.mp4")
        delete.assert_called_once()  # placeholder removed
        update_sql = cur.execute.call_args_list[-1].args[0]
        self.assertIn("storage_video_key", update_sql)

    def test_403_triggers_refresh_then_retry(self):
        conn, _ = _mock_conn(
            fetchone_result=(1, "abc", 2, "http://cdn/old.mp4", None)
        )
        with patch(
            "ingest_hub.media.reel_worker.download_video_public_first",
            side_effect=[
                PermissionError("403"),
                (b"videobytes", "video/mp4"),
            ],
        ) as dl, patch(
            "ingest_hub.media.reel_worker._refresh_post_from_ig",
            return_value={"video_url": "http://cdn/new.mp4"},
        ), patch(
            "ingest_hub.media.reel_worker.get_minio_client"
        ), patch(
            "ingest_hub.media.reel_worker.ensure_bucket"
        ), patch(
            "ingest_hub.media.reel_worker.object_exists",
            # Fast path probes .mov/.mp4/.webm (miss), then the post-download
            # check for the true key hits.
            side_effect=[False, False, False, True],
        ), patch(
            "ingest_hub.media.reel_worker.upload_bytes"
        ):
            result = reel_worker.process_reel_job(
                conn, {"id": 1, "saved_post_pk": 1}
            )
        self.assertEqual(result, "done")
        self.assertEqual(dl.call_args_list[1].args[0], "http://cdn/new.mp4")

    def test_existing_object_skips_download(self):
        """Kill-window recovery: upload done, DB update missed.

        The object is already in storage; the worker must reuse it without
        re-downloading the video bytes.
        """
        conn, cur = _mock_conn(
            fetchone_result=(1, "abc", 2, "http://cdn/v.mp4", None)
        )
        with patch(
            "ingest_hub.media.reel_worker.download_video_public_first"
        ) as dl, patch(
            "ingest_hub.media.reel_worker.get_minio_client"
        ), patch(
            "ingest_hub.media.reel_worker.ensure_bucket"
        ), patch(
            "ingest_hub.media.reel_worker.object_exists", return_value=True
        ), patch(
            "ingest_hub.media.reel_worker.upload_bytes"
        ) as upload:
            result = reel_worker.process_reel_job(
                conn, {"id": 1, "saved_post_pk": 1}
            )
        self.assertEqual(result, "done")
        dl.assert_not_called()
        upload.assert_not_called()
        update_sql = cur.execute.call_args_list[-1].args[0]
        self.assertIn("storage_video_key", update_sql)


class VideoDownloadTests(unittest.TestCase):
    def _resp(self, chunks, content_type="video/mp4"):
        response = MagicMock()
        response.__enter__.return_value = response
        response.__exit__.return_value = False
        response.headers.get.return_value = content_type
        response.read.side_effect = list(chunks) + [b""]
        return response

    def test_oversize_video_aborts(self):
        response = self._resp([b"x" * 100, b"y" * 100])
        with patch(
            "ingest_hub.media.download.urlopen", return_value=response
        ):
            with self.assertRaises(VideoTooLargeError):
                download_video_bytes(
                    "http://cdn/v.mp4", 5, "ua", max_bytes=150
                )

    def test_non_video_content_type_rejected(self):
        response = self._resp([b"data"], content_type="text/html")
        with patch(
            "ingest_hub.media.download.urlopen", return_value=response
        ):
            with self.assertRaises(ValueError):
                download_video_bytes(
                    "http://cdn/v.mp4", 5, "ua", max_bytes=10**6
                )

    def test_guess_video_ext(self):
        self.assertEqual(guess_video_ext("http://x/v", "video/mp4"), ".mp4")
        self.assertEqual(
            guess_video_ext("http://x/v", "video/quicktime; codecs=avc1"), ".mov"
        )
        self.assertEqual(guess_video_ext("http://x/v.mov", None), ".mov")
        self.assertEqual(guess_video_ext("http://x/v", None), ".mp4")


class DownloadWithRefreshTests(unittest.TestCase):
    """An already-expired signed CDN URL must skip the doomed first attempt.

    The public try and its cookie retry would both 403 for certain, so the
    worker goes straight to the metadata refresh instead of burning requests
    (and cookie uses) on the dead URL.
    """

    @staticmethod
    def _url_with_expiry(offset_seconds: int) -> str:
        ts = int(datetime.now(timezone.utc).timestamp()) + offset_seconds
        return f"http://cdn/v.mp4?oe={ts:x}"

    def test_expired_url_skips_straight_to_refresh(self):
        with patch(
            "ingest_hub.media.reel_worker.download_video_public_first",
            return_value=(b"videobytes", "video/mp4"),
        ) as dl, patch(
            "ingest_hub.media.reel_worker._refresh_post_from_ig",
            return_value={"video_url": "http://cdn/new.mp4"},
        ) as refresh:
            data, ct = reel_worker._download_with_refresh(
                1, "abc", self._url_with_expiry(-86400)
            )
        self.assertEqual(data, b"videobytes")
        self.assertEqual(ct, "video/mp4")
        refresh.assert_called_once_with(1, "abc")
        dl.assert_called_once()
        # Only the retry with the fresh URL; the expired URL was never fetched.
        self.assertEqual(dl.call_args.args[0], "http://cdn/new.mp4")

    def test_unexpired_url_keeps_403_then_refresh_flow(self):
        url = self._url_with_expiry(86400)
        with patch(
            "ingest_hub.media.reel_worker.download_video_public_first",
            side_effect=[PermissionError("403"), (b"videobytes", "video/mp4")],
        ) as dl, patch(
            "ingest_hub.media.reel_worker._refresh_post_from_ig",
            return_value={"video_url": "http://cdn/new.mp4"},
        ) as refresh:
            data, _ = reel_worker._download_with_refresh(1, "abc", url)
        self.assertEqual(data, b"videobytes")
        refresh.assert_called_once_with(1, "abc")
        self.assertEqual(len(dl.call_args_list), 2)
        self.assertEqual(dl.call_args_list[0].args[0], url)
        self.assertEqual(dl.call_args_list[1].args[0], "http://cdn/new.mp4")

    def test_url_without_expiry_param_uses_normal_flow(self):
        with patch(
            "ingest_hub.media.reel_worker.download_video_public_first",
            return_value=(b"videobytes", "video/mp4"),
        ) as dl, patch(
            "ingest_hub.media.reel_worker._refresh_post_from_ig",
        ) as refresh:
            data, _ = reel_worker._download_with_refresh(1, "abc", "http://cdn/v.mp4")
        self.assertEqual(data, b"videobytes")
        refresh.assert_not_called()
        dl.assert_called_once()
        self.assertEqual(dl.call_args.args[0], "http://cdn/v.mp4")


if __name__ == "__main__":
    unittest.main()
