"""Telegram social-ingest regressions for dry-run propagation and scheduling."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from ig_saves_manager.capture import bot, state
from ig_saves_manager.ingest.models import IngestResult


class _FakeStatusMessage:
    def __init__(self):
        self.message_id = 200


class _FakeIncomingMessage:
    def __init__(self, text: str):
        self.text = text
        self.message_id = 100
        self.replies = []

    async def reply_text(self, text, reply_markup=None):
        status = _FakeStatusMessage()
        self.replies.append((text, reply_markup, status))
        return status


class _FakeProgress:
    def __init__(self, message, header=None):
        self.message = message
        self.message_id = message.message_id
        self.header = header
        self.notifications = []
        self.finished = []

    def notify(self, stage, detail=""):
        self.notifications.append((stage, detail))

    async def finish(self, text, reply_markup=None):
        self.finished.append((text, reply_markup))


class TelegramSocialDryRunTests(unittest.IsolatedAsyncioTestCase):
    async def _run_social_message(self, *, dry_run: bool):
        captured = []
        fake_message = _FakeIncomingMessage("https://x.com/tester/status/1234567890")
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=1),
            effective_user=SimpleNamespace(id=1),
            message=fake_message,
        )

        def fake_ingest(*args, **kwargs):
            captured.append(kwargs["dry_run"])
            return IngestResult(
                ok=True,
                dry_run=kwargs["dry_run"],
                platform="x",
                code="1234567890",
                post_count=1,
                post_url="https://x.com/tester/status/1234567890",
                author_username="tester",
                collection_name="X Posts",
            )

        with patch.object(bot, "_authorized", return_value=True), \
             patch.object(bot, "TelegramProgress", _FakeProgress), \
             patch.object(bot, "schedule_social_media") as schedule_social_media, \
             patch.object(state, "DRY_RUN", dry_run), \
             patch.object(state, "ingest_social_url", side_effect=fake_ingest), \
             patch.object(bot, "pending", {}):
            await bot.handle_message(update, AsyncMock())

        return {
            "captured_dry_run": captured,
            "schedule_calls": schedule_social_media.call_count,
            "replies": fake_message.replies,
        }

    async def test_live_telegram_social_ingest_schedules_once(self):
        result = await self._run_social_message(dry_run=False)

        self.assertEqual(result["captured_dry_run"], [False])
        self.assertEqual(result["schedule_calls"], 1)

    async def test_dry_run_telegram_social_ingest_does_not_schedule(self):
        result = await self._run_social_message(dry_run=True)

        self.assertEqual(result["captured_dry_run"], [True])
        self.assertEqual(result["schedule_calls"], 0)


if __name__ == "__main__":
    unittest.main()
