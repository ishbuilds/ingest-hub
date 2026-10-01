"""Tests for public-first Instagram media access with authenticated fallback."""
import os
import unittest
from unittest.mock import Mock, patch

from ingest_hub import instagram_access


class InstagramAccessTests(unittest.TestCase):
    def setUp(self):
        instagram_access.reset_clients()

    def tearDown(self):
        instagram_access.reset_clients()

    @patch.dict(os.environ, {"INSTAGRAM_SESSION_ID": "fallback-session"})
    def test_public_success_does_not_initialize_authenticated_client(self):
        public = Mock()
        public.media_pk_from_url.return_value = 123
        public.media_info_gql.return_value = "public-media"

        with patch("ingest_hub.instagram_access._new_client", return_value=public) as factory:
            result = instagram_access.fetch_media_from_url(
                "https://www.instagram.com/reel/example/"
            )

        self.assertEqual(result, "public-media")
        self.assertEqual(factory.call_count, 1)
        public.media_info_gql.assert_called_once_with(123)
        public.login_by_sessionid.assert_not_called()

    @patch.dict(os.environ, {"INSTAGRAM_SESSION_ID": "fallback-session"})
    def test_public_failure_uses_authenticated_private_fallback(self):
        public = Mock()
        public.media_info_gql.side_effect = RuntimeError("public blocked")
        authenticated = Mock()
        authenticated.media_info_v1.return_value = "private-media"

        with patch(
            "ingest_hub.instagram_access._new_client", side_effect=[public, authenticated]
        ):
            result = instagram_access.fetch_media_by_pk(456)

        self.assertEqual(result, "private-media")
        public.media_info_gql.assert_called_once_with(456)
        authenticated.login_by_sessionid.assert_called_once_with("fallback-session")
        authenticated.media_info_v1.assert_called_once_with(456)

    @patch.dict(os.environ, {}, clear=True)
    def test_public_failure_without_session_is_explicit(self):
        public = Mock()
        public.media_info_gql.side_effect = RuntimeError("public blocked")

        with patch("ingest_hub.instagram_access._new_client", return_value=public):
            with self.assertRaisesRegex(
                instagram_access.InstagramAccessError,
                "INSTAGRAM_SESSION_ID is not configured",
            ):
                instagram_access.fetch_media_by_pk(789)

    @patch.dict(os.environ, {"INSTAGRAM_SESSION_ID": "fallback-session"})
    def test_authenticated_client_is_reused(self):
        public = Mock()
        public.media_info_gql.side_effect = RuntimeError("public blocked")
        authenticated = Mock()
        authenticated.media_info_v1.side_effect = ["first", "second"]

        with patch(
            "ingest_hub.instagram_access._new_client", side_effect=[public, authenticated]
        ) as factory:
            self.assertEqual(instagram_access.fetch_media_by_pk(1), "first")
            self.assertEqual(instagram_access.fetch_media_by_pk(2), "second")

        self.assertEqual(factory.call_count, 2)
        authenticated.login_by_sessionid.assert_called_once_with("fallback-session")


if __name__ == "__main__":
    unittest.main()
