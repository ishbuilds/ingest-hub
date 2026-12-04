"""Config validation: INSTAGRAM_SESSION_ID is optional (public-first lookup)."""
import importlib
import os
import unittest
from unittest.mock import patch


BASE_ENV = {
    "TELEGRAM_BOT_TOKEN": "token",
    "TELEGRAM_ALLOWED_CHAT_ID": "123",
    "INGEST_TOKEN": "ingest",
    "DATABASE_URL": "postgresql://localhost/db",
}


def _load_config(env):
    with patch.dict(os.environ, env, clear=True):
        import ingest_hub.capture.config as config

        return importlib.reload(config)


class ValidateTests(unittest.TestCase):
    def test_session_id_optional(self):
        """validate() passes without INSTAGRAM_SESSION_ID."""
        config = _load_config(BASE_ENV)
        try:
            config.validate()
        except SystemExit as e:
            self.fail(f"validate() exited unexpectedly: {e}")

    def test_session_id_present_still_passes(self):
        config = _load_config({**BASE_ENV, "INSTAGRAM_SESSION_ID": "abc"})
        try:
            config.validate()
        except SystemExit as e:
            self.fail(f"validate() exited unexpectedly: {e}")

    def test_truly_required_vars_still_fail(self):
        env = {**BASE_ENV}
        del env["DATABASE_URL"]
        config = _load_config(env)
        with self.assertRaises(SystemExit):
            config.validate()


class AllowedIdsTests(unittest.TestCase):
    def test_single_id_still_works(self):
        config = _load_config(BASE_ENV)
        self.assertEqual(config.TELEGRAM_ALLOWED_IDS, frozenset({123}))
        config.validate()

    def test_comma_separated_list(self):
        config = _load_config({**BASE_ENV, "TELEGRAM_ALLOWED_CHAT_ID": "123, 456,-1009"})
        self.assertEqual(config.TELEGRAM_ALLOWED_IDS, frozenset({123, 456, -1009}))
        config.validate()

    def test_invalid_entry_fails_validation(self):
        config = _load_config({**BASE_ENV, "TELEGRAM_ALLOWED_CHAT_ID": "123,abc"})
        self.assertEqual(config.TELEGRAM_ALLOWED_IDS, frozenset())
        with self.assertRaises(SystemExit):
            config.validate()

    def test_only_separators_fails_validation(self):
        config = _load_config({**BASE_ENV, "TELEGRAM_ALLOWED_CHAT_ID": " , "})
        with self.assertRaises(SystemExit):
            config.validate()


if __name__ == "__main__":
    unittest.main()
