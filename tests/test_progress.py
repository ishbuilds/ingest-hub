"""Tests for Telegram ingest progress updates."""
import asyncio
import unittest
from unittest.mock import patch

from ingest_hub.capture import progress as progress_mod
from ingest_hub.capture.progress import TelegramProgress
from ingest_hub.ingest import pipeline


class FakeMessage:
    """Minimal stand-in for a telegram Message that records every edit."""

    def __init__(self, message_id=1, fail_edits=False):
        self.message_id = message_id
        self.edits: list[tuple[str, object]] = []
        self.replies: list[str] = []
        self.fail_edits = fail_edits

    async def edit_text(self, text, reply_markup=None):
        if self.fail_edits:
            raise RuntimeError("message can't be edited")
        self.edits.append((text, reply_markup))

    async def reply_text(self, text, reply_markup=None):
        self.replies.append(text)
        return FakeMessage(message_id=self.message_id + 1)


class TelegramProgressTests(unittest.TestCase):
    def setUp(self):
        # Real sleeps would make these tests wait on the edit throttle.
        patcher = patch.object(progress_mod, "MIN_EDIT_INTERVAL_S", 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_stages_render_as_checklist_with_current_step(self):
        async def main():
            msg = FakeMessage()
            p = TelegramProgress(msg)
            p.notify("fetching")
            p.notify("fetched", "Reel by @someone")
            p.notify("classifying")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return msg.edits

        edits = asyncio.run(main())
        self.assertTrue(edits, "expected at least one edit")
        final = edits[-1][0]
        self.assertIn("✅ Fetched Reel by @someone", final)
        self.assertIn("⏳ Choosing a collection with AI…", final)

    def test_silent_stages_do_not_render(self):
        async def main():
            msg = FakeMessage()
            p = TelegramProgress(msg)
            p.notify("job_created", "abc-123")
            p.notify("filed", "Inbox")
            await asyncio.sleep(0)
            return msg.edits

        self.assertEqual(asyncio.run(main()), [])

    def test_finish_replaces_checklist_and_keeps_markup(self):
        async def main():
            msg = FakeMessage()
            p = TelegramProgress(msg)
            p.notify("fetching")
            await asyncio.sleep(0)
            await p.finish("Saved to Fitness", reply_markup="kb")
            return msg.edits

        edits = asyncio.run(main())
        self.assertEqual(edits[-1], ("Saved to Fitness", "kb"))

    def test_notify_after_finish_is_ignored(self):
        async def main():
            msg = FakeMessage()
            p = TelegramProgress(msg)
            await p.finish("Saved to Fitness")
            p.notify("classifying")
            await asyncio.sleep(0)
            return msg.edits

        edits = asyncio.run(main())
        self.assertEqual(len(edits), 1)
        self.assertEqual(edits[0][0], "Saved to Fitness")

    def test_append_preserves_final_markup(self):
        async def main():
            msg = FakeMessage()
            p = TelegramProgress(msg)
            await p.finish("Saved to Fitness", reply_markup="kb")
            await p.append("🖼 Saved 1 image(s)")
            return msg.edits

        text, markup = asyncio.run(main())[-1]
        self.assertEqual(text, "Saved to Fitness\n🖼 Saved 1 image(s)")
        self.assertEqual(markup, "kb")

    def test_finish_falls_back_to_reply_when_edit_fails(self):
        async def main():
            msg = FakeMessage(fail_edits=True)
            p = TelegramProgress(msg)
            await p.finish("Saved to Fitness")
            return msg.replies

        self.assertEqual(asyncio.run(main()), ["Saved to Fitness"])


class PipelineProgressTests(unittest.TestCase):
    def test_emitter_logs_and_forwards_every_stage(self):
        seen = []
        emit = pipeline._make_emitter("http://x", "telegram", lambda s, d: seen.append((s, d)))
        emit("fetching", "http://x")
        emit("done")
        self.assertEqual(seen, [("fetching", "http://x"), ("done", "")])

    def test_failing_hook_does_not_break_ingest(self):
        def boom(stage, detail):
            raise RuntimeError("hook exploded")

        emit = pipeline._make_emitter("http://x", "telegram", boom)
        emit("fetching")  # must not raise

    def test_emitter_works_without_a_hook(self):
        emit = pipeline._make_emitter("http://x", "api", None)
        emit("fetching")  # must not raise

    def test_describe_media_labels_type_and_author(self):
        class User:
            username = "someone"

        class Media:
            media_type = 2
            user = User()

        self.assertEqual(pipeline._describe_media(Media()), "Reel by @someone")

    def test_describe_media_tolerates_missing_author(self):
        class Media:
            media_type = None
            user = None

        self.assertEqual(pipeline._describe_media(Media()), "Post by unknown author")


if __name__ == "__main__":
    unittest.main()
