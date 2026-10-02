"""Tests for check_stale_uploads.py."""
import unittest
from unittest.mock import MagicMock

import check_stale_uploads


def _paginator(pages):
    paginator = MagicMock()
    paginator.paginate.return_value = pages
    client = MagicMock()
    client.get_paginator.return_value = paginator
    return client


class ListStaleUploadsTests(unittest.TestCase):
    def test_empty_bucket(self):
        client = _paginator([{}])
        self.assertEqual(
            check_stale_uploads.list_stale_uploads(client, "ig-saves"), []
        )

    def test_collects_across_pages(self):
        upload = {"Key": "posts/1/video.mp4", "UploadId": "abc",
                  "Initiated": "2026-10-02"}
        client = _paginator(
            [{"Uploads": [upload]}, {"Uploads": []}, {}]
        )
        self.assertEqual(
            check_stale_uploads.list_stale_uploads(client, "ig-saves"),
            [upload],
        )


if __name__ == "__main__":
    unittest.main()
