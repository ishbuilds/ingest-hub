"""Live-updating Telegram status message for long-running ingests."""
from __future__ import annotations

import asyncio
import threading


# Telegram throttles repeated edits to the same message, and the database stages
# finish in milliseconds, so refreshes are coalesced rather than sent per stage.
MIN_EDIT_INTERVAL_S = 0.8

# Stages that describe work in flight.
_CURRENT_LABELS = {
    "received": "Reading link",
    "fetching": "Fetching post from Instagram",
    "saving": "Saving post",
    "classifying": "Choosing a collection with AI",
    "downloading_media": "Downloading image",
}

# Stages that describe finished work, kept as a checklist.
_DONE_LABELS = {
    "fetched": "Fetched {detail}",
    "saved": "Saved post ({detail})",
    "classified": "Filed under {detail}",
    "collection_created": "Created collection {detail}",
    "collection_resolved": "Using collection {detail}",
    "classify_fallback": "No confident match, using Inbox",
    "media_saved": "Image saved",
}

# Stages that only matter in the logs.
_SILENT_STAGES = {"job_created", "filed", "done", "failed"}


class TelegramProgress:
    """Owns one Telegram message and rewrites it as ingest stages complete.

    ``notify`` is safe to call from the worker thread running the ingest; the
    actual edits are marshalled onto the event loop that created this object.
    """

    def __init__(self, message, header: str = "Working on your link"):
        self._message = message
        self._header = header
        self._loop = asyncio.get_running_loop()
        self._lock = threading.Lock()
        self._done: list[str] = []
        self._current: str | None = None
        self._finished = False
        self._last_sent = ""
        self._final_markup = None
        self._refresh_task: asyncio.Task | None = None

    @property
    def message_id(self) -> int:
        return self._message.message_id

    def notify(self, stage: str, detail: str = "") -> None:
        """Record a stage and schedule a message refresh. Thread-safe."""
        with self._lock:
            if self._finished or not self._apply(stage, detail):
                return
        self._loop.call_soon_threadsafe(self._request_refresh)

    def _apply(self, stage: str, detail: str) -> bool:
        """Update render state. Returns whether anything user-visible changed."""
        if stage in _SILENT_STAGES:
            if stage in ("done", "failed") and self._current is not None:
                self._current = None
                return True
            return False
        if stage in _DONE_LABELS:
            line = _DONE_LABELS[stage].format(detail=detail or "").strip()
            self._done.append(line)
            self._current = None
            return True
        label = _CURRENT_LABELS.get(stage)
        if label is None or label == self._current:
            return False
        self._current = label
        return True

    def _render(self) -> str:
        with self._lock:
            lines = [self._header]
            if self._done or self._current:
                lines.append("")
            lines.extend(f"✅ {line}" for line in self._done)
            if self._current:
                lines.append(f"⏳ {self._current}…")
            return "\n".join(lines)

    def _request_refresh(self) -> None:
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = asyncio.create_task(self._refresh_loop())

    async def _refresh_loop(self) -> None:
        """Edit the message until the rendered text stops changing."""
        while True:
            text = self._render()
            with self._lock:
                if self._finished:
                    return
            if text == self._last_sent:
                return
            if not await self._edit(text):
                return
            self._last_sent = text
            await asyncio.sleep(MIN_EDIT_INTERVAL_S)

    async def _edit(self, text: str, reply_markup=None) -> bool:
        """Edit the tracked message, reporting whether the edit is worth retrying."""
        try:
            await self._message.edit_text(text, reply_markup=reply_markup)
            return True
        except Exception as exc:
            if "not modified" in str(exc).lower():
                return True
            print(f"[telegram] status edit failed: {exc}", flush=True)
            return False

    async def finish(self, text: str, reply_markup=None) -> None:
        """Replace the status checklist with the final result text."""
        with self._lock:
            self._finished = True
            self._current = None
        task = self._refresh_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._last_sent = text
        self._final_markup = reply_markup
        if await self._edit(text, reply_markup=reply_markup):
            return
        # The result matters more than the status message, so fall back to a reply.
        try:
            self._message = await self._message.reply_text(text, reply_markup=reply_markup)
        except Exception as exc:
            print(f"[telegram] could not deliver result: {exc}", flush=True)

    async def append(self, line: str) -> None:
        """Append a line to the finished message, preserving its keyboard."""
        text = f"{self._last_sent}\n{line}"
        if await self._edit(text, reply_markup=self._final_markup):
            self._last_sent = text
