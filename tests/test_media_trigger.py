"""Tests for background media persistence triggers after capture."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ingest_hub.capture import media_trigger


def _result(*, ok=True, dry_run=False, pk=123):
    return SimpleNamespace(ok=ok, dry_run=dry_run, pk=pk)


def _social_result(*, ok=True, dry_run=False, platform="x", code="root123"):
    return SimpleNamespace(ok=ok, dry_run=dry_run, platform=platform, code=code)


class ScheduleMediaTests(unittest.TestCase):
    def _schedule(self, result):
        """Run schedule_media on a live loop and return the pks it processed."""
        processed = []

        async def fake_trigger(post_pk, progress=None):
            processed.append(post_pk)

        async def main():
            with patch.object(media_trigger, "_trigger_media_worker", fake_trigger):
                media_trigger.schedule_media(result)
                await asyncio.sleep(0)
            return processed

        return asyncio.run(main())

    def test_successful_live_ingest_is_scheduled(self):
        self.assertEqual(self._schedule(_result(pk=456)), [456])

    def test_failed_ingest_is_not_scheduled(self):
        self.assertEqual(self._schedule(_result(ok=False)), [])

    def test_dry_run_is_not_scheduled(self):
        self.assertEqual(self._schedule(_result(dry_run=True)), [])

    def test_missing_pk_is_not_scheduled(self):
        self.assertEqual(self._schedule(_result(pk=None)), [])

    def test_task_reference_is_held_until_done(self):
        async def main():
            started = asyncio.Event()

            async def slow_trigger(post_pk, progress=None):
                started.set()
                await asyncio.sleep(0)

            with patch.object(media_trigger, "_trigger_media_worker", slow_trigger):
                media_trigger.schedule_media(_result())
                await started.wait()
                held = len(media_trigger._pending_tasks)
                await asyncio.gather(*media_trigger._pending_tasks)
            return held, len(media_trigger._pending_tasks)

        held_during, held_after = asyncio.run(main())
        self.assertEqual(held_during, 1)
        self.assertEqual(held_after, 0)


class ScheduleSocialMediaTests(unittest.TestCase):
    """Verify schedule_social_media guards on ok/dry_run/platform/code."""

    def _schedule(self, result):
        """Run schedule_social_media on a live loop; return (platform, root_id) pairs."""
        processed = []

        async def fake_trigger(platform, thread_root_id, progress=None):
            processed.append((platform, thread_root_id))

        async def main():
            with patch.object(media_trigger, "_trigger_social_media_worker", fake_trigger):
                media_trigger.schedule_social_media(result)
                await asyncio.sleep(0)
            return processed

        return asyncio.run(main())

    def test_successful_live_social_is_scheduled(self):
        self.assertEqual(
            self._schedule(_social_result(platform="x", code="r1")),
            [("x", "r1")],
        )

    def test_failed_social_is_not_scheduled(self):
        self.assertEqual(self._schedule(_social_result(ok=False)), [])

    def test_dry_run_social_is_not_scheduled(self):
        self.assertEqual(self._schedule(_social_result(dry_run=True)), [])

    def test_missing_platform_is_not_scheduled(self):
        self.assertEqual(self._schedule(_social_result(platform=None)), [])

    def test_missing_code_is_not_scheduled(self):
        self.assertEqual(self._schedule(_social_result(code=None)), [])


class EveryIngestPathSchedulesMediaTests(unittest.TestCase):
    """Guards the regression where Telegram paths silently stopped saving media."""

    def test_all_capture_ingest_modules_call_schedule_media(self):
        import inspect
        import re

        from ingest_hub.capture import api, bot, callbacks

        for module in (api, bot, callbacks):
            source = inspect.getsource(module)
            self.assertRegex(
                source,
                r"schedule_media\(result",
                f"{module.__name__} ingests posts but never schedules media",
            )

    def test_telegram_ingest_call_sites_are_all_covered(self):
        import inspect
        import re

        from ingest_hub.capture import bot, callbacks

        for module in (bot, callbacks):
            source = inspect.getsource(module)
            ingest_calls = len(re.findall(r"await _run_ingest\(", source))
            scheduled = len(re.findall(r"schedule_media\(result", source))
            self.assertEqual(
                ingest_calls,
                scheduled,
                f"{module.__name__} has {ingest_calls} ingest call(s) "
                f"but only {scheduled} schedule_media call(s)",
            )


if __name__ == "__main__":
    unittest.main()
