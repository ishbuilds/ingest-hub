"""Capture process configuration and env validation."""
import os
import sys


TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_ALLOWED_CHAT_ID_RAW = os.environ.get("TELEGRAM_ALLOWED_CHAT_ID", "")
INGEST_TOKEN = os.environ.get("INGEST_TOKEN", "")
INSTAGRAM_SESSION_ID = os.environ.get("INSTAGRAM_SESSION_ID", "")
DATABASE_URL = os.environ.get("DATABASE_URL", "")
CAPTURE_HOST = os.environ.get("CAPTURE_HOST", "0.0.0.0")
CAPTURE_PORT = int(os.environ.get("CAPTURE_PORT", "8787"))


def validate() -> None:
    """Exit if any required capture env var is missing.

    INSTAGRAM_SESSION_ID is intentionally optional: Instagram lookup is
    public-first and the authenticated session is only a fallback.
    """
    _missing = [
        k for k, v in {
            "TELEGRAM_BOT_TOKEN": TELEGRAM_BOT_TOKEN,
            "TELEGRAM_ALLOWED_CHAT_ID": TELEGRAM_ALLOWED_CHAT_ID_RAW,
            "INGEST_TOKEN": INGEST_TOKEN,
            "DATABASE_URL": DATABASE_URL,
        }.items() if not v
    ]
    if _missing:
        print(f"Missing required env vars: {', '.join(_missing)}", file=sys.stderr)
        sys.exit(1)


TELEGRAM_ALLOWED_CHAT_ID = int(TELEGRAM_ALLOWED_CHAT_ID_RAW) if TELEGRAM_ALLOWED_CHAT_ID_RAW else 0
