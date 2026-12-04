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
    if _ALLOWED_IDS_ERROR or not TELEGRAM_ALLOWED_IDS:
        detail = _ALLOWED_IDS_ERROR or "no IDs found"
        print(
            f"Invalid TELEGRAM_ALLOWED_CHAT_ID ({detail}); expected one or more "
            "comma-separated Telegram IDs",
            file=sys.stderr,
        )
        sys.exit(1)


def parse_allowed_ids(raw: str) -> frozenset[int]:
    """Parse TELEGRAM_ALLOWED_CHAT_ID: one or more Telegram user/chat IDs.

    Accepts a single ID (backwards compatible) or a list separated by commas
    and/or whitespace, e.g. "111,222" or "111, -1002223334444".
    Raises ValueError on any entry that is not an integer.
    """
    ids = set()
    for part in raw.replace(",", " ").split():
        try:
            ids.add(int(part))
        except ValueError:
            raise ValueError(f"not a Telegram ID: {part!r}") from None
    return frozenset(ids)


try:
    TELEGRAM_ALLOWED_IDS = parse_allowed_ids(TELEGRAM_ALLOWED_CHAT_ID_RAW)
    _ALLOWED_IDS_ERROR = ""
except ValueError as exc:
    TELEGRAM_ALLOWED_IDS = frozenset()
    _ALLOWED_IDS_ERROR = str(exc)
