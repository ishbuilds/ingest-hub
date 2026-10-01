"""Tests for media downloads: public CDN first, session cookie never leaks."""
import os
import unittest
from unittest.mock import MagicMock, patch

from ingest_hub.media import download


class MediaDownloadTests(unittest.TestCase):
    @patch.dict(os.environ, {"INSTAGRAM_SESSION_ID": "must-not-be-sent"})
    def test_public_cdn_download_does_not_send_session_cookie(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.headers.get.return_value = "image/jpeg"
        response.read.return_value = b"image-bytes"

        with patch("ingest_hub.media.download.urlopen", return_value=response) as opened:
            data, content_type = download.download_image_bytes(
                "https://cdn.example.test/image.jpg",
                timeout_s=5,
                user_agent="test-agent",
            )

        request = opened.call_args.args[0]
        self.assertIsNone(request.get_header("Cookie"))
        self.assertEqual(data, b"image-bytes")
        self.assertEqual(content_type, "image/jpeg")

    @patch.dict(os.environ, {"INSTAGRAM_SESSION_ID": "fallback-session"})
    def test_cdn_403_retries_with_authenticated_cookie(self):
        with patch(
            "ingest_hub.media.download.download_image_bytes",
            side_effect=[PermissionError("403"), (b"private-image", "image/jpeg")],
        ) as download_fn:
            result = download.download_image_public_first(
                "https://cdn.example.test/private.jpg",
                timeout_s=5,
                user_agent="test-agent",
            )

        self.assertEqual(result, (b"private-image", "image/jpeg"))
        self.assertEqual(download_fn.call_count, 2)
        self.assertNotIn("authenticated", download_fn.call_args_list[0].kwargs)
        self.assertTrue(download_fn.call_args_list[1].kwargs["authenticated"])


if __name__ == "__main__":
    unittest.main()
