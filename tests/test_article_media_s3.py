"""Verify article media flows to S3 through the social media worker.

Uses mocks (no DB, no network, no storage): feeds the worker the exact
media JSONB shape an ingested X Article stores in social_posts.media and
asserts every image is uploaded and linked back with a storage_key.
"""
import unittest
from unittest.mock import patch

from ingest_hub.media import social_worker
from ingest_hub.media.models import MediaStats
from ingest_hub.ingest.social import _preserve_storage_keys


# Exact shape stored by _upsert_social_post for an article tweet:
# MediaItem.to_dict() for cover + inline images.
ARTICLE_MEDIA_JSON = [
    {
        "kind": "photo",
        "url": "https://pbs.twimg.com/media/cover.jpg",
        "thumbnail_url": "https://pbs.twimg.com/media/cover.jpg",
        "width": 1200,
        "height": 630,
        "duration": None,
    },
    {
        "kind": "photo",
        "url": "https://pbs.twimg.com/media/inline1.jpg",
        "thumbnail_url": "https://pbs.twimg.com/media/inline1.jpg",
        "width": 800,
        "height": 600,
        "duration": None,
    },
]


class FakeCursor:
    def __init__(self, rows, calls):
        self._rows = rows
        self._calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self._calls.append((sql, params))

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeConn:
    def __init__(self, rows):
        self._rows = rows
        self.calls = []
        self.autocommit = False
        self.closed = False

    def cursor(self):
        return FakeCursor(self._rows, self.calls)

    def close(self):
        self.closed = True


class ArticleMediaToS3Tests(unittest.TestCase):
    def _run_worker(self, media_json):
        rows = [("2032489770648256956", [dict(m) for m in media_json])]
        conn = FakeConn(rows)
        uploaded = []
        with patch.object(social_worker, "get_conn", return_value=conn), \
             patch.object(social_worker, "get_minio_client", return_value=object()), \
             patch.object(social_worker, "ensure_bucket"), \
             patch.object(social_worker, "object_exists", return_value=False), \
             patch.object(
                 social_worker, "download_social_image",
                 side_effect=lambda url, t, ua: (b"img-bytes", "image/jpeg"),
             ), \
             patch.object(
                 social_worker, "upload_bytes",
                 side_effect=lambda c, b, k, d, ct: uploaded.append(k),
             ):
            stats = social_worker.process_social_media("x", "2032489770648256956")
        return stats, uploaded, conn

    def test_all_article_images_uploaded_to_s3(self):
        stats, uploaded, conn = self._run_worker(ARTICLE_MEDIA_JSON)
        self.assertEqual(stats.images_uploaded, 2)
        self.assertEqual(stats.image_failures, 0)
        # Cover first, then inline — deterministic keys.
        self.assertEqual(
            uploaded,
            [
                "social/x/2032489770648256956/0.jpg",
                "social/x/2032489770648256956/1.jpg",
            ],
        )

    def test_storage_keys_written_back_to_media_json(self):
        stats, uploaded, conn = self._run_worker(ARTICLE_MEDIA_JSON)
        updates = [c for c in conn.calls if "UPDATE social_posts SET media" in c[0]]
        self.assertEqual(len(updates), 1)
        written = updates[0][1][0]  # the Jsonb-wrapped list
        items = written.obj if hasattr(written, "obj") else written
        self.assertEqual(
            [i["storage_key"] for i in items],
            [
                "social/x/2032489770648256956/0.jpg",
                "social/x/2032489770648256956/1.jpg",
            ],
        )

    def test_rerun_skips_already_stored_images(self):
        """Idempotency: items with storage_key are not re-downloaded."""
        with_keys = [dict(m) for m in ARTICLE_MEDIA_JSON]
        with_keys[0]["storage_key"] = "social/x/2032489770648256956/0.jpg"
        with_keys[1]["storage_key"] = "social/x/2032489770648256956/1.jpg"
        stats, uploaded, _ = self._run_worker(with_keys)
        self.assertEqual(stats.images_uploaded, 0)
        self.assertEqual(stats.images_skipped_existing, 2)
        self.assertEqual(uploaded, [])


class StorageKeyPreservationTests(unittest.TestCase):
    """Re-ingesting a post must not wipe S3 keys the worker already wrote
    (IG-saves parity: its resource upsert never touches S3 key columns)."""

    def _preserve(self, existing_media, fresh_media):
        rows = [(existing_media,)]
        conn = FakeConn(rows)
        fresh = [dict(m) for m in fresh_media]
        _preserve_storage_keys(conn, "x", "2032489770648256956", fresh)
        return fresh

    def test_keys_carried_over_by_url_match(self):
        existing = [
            {"kind": "photo", "url": "https://pbs.twimg.com/media/cover.jpg",
             "storage_key": "social/x/2032489770648256956/0.jpg"},
            {"kind": "photo", "url": "https://pbs.twimg.com/media/inline1.jpg",
             "storage_key": "social/x/2032489770648256956/1.jpg"},
        ]
        fresh = self._preserve(existing, ARTICLE_MEDIA_JSON)
        self.assertEqual(
            [i.get("storage_key") for i in fresh],
            ["social/x/2032489770648256956/0.jpg",
             "social/x/2032489770648256956/1.jpg"],
        )

    def test_no_existing_row_leaves_media_untouched(self):
        conn = FakeConn([])  # fetchone() -> None
        fresh = [dict(m) for m in ARTICLE_MEDIA_JSON]
        _preserve_storage_keys(conn, "x", "2032489770648256956", fresh)
        self.assertTrue(all("storage_key" not in i for i in fresh))

    def test_new_image_without_key_is_left_alone(self):
        existing = [
            {"kind": "photo", "url": "https://pbs.twimg.com/media/cover.jpg",
             "storage_key": "social/x/2032489770648256956/0.jpg"},
        ]
        fresh_media = ARTICLE_MEDIA_JSON + [{
            "kind": "photo", "url": "https://pbs.twimg.com/media/new.jpg",
            "thumbnail_url": "https://pbs.twimg.com/media/new.jpg",
            "width": None, "height": None, "duration": None,
        }]
        fresh = self._preserve(existing, fresh_media)
        self.assertEqual(fresh[0].get("storage_key"), "social/x/2032489770648256956/0.jpg")
        self.assertNotIn("storage_key", fresh[2])


if __name__ == "__main__":
    unittest.main()
