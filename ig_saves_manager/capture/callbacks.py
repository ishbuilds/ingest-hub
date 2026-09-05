"""Telegram inline-keyboard callback handler."""
import asyncio

from telegram import Update
from telegram.ext import ContextTypes

from ig_saves_manager.capture.keyboards import build_collection_keyboard
from ig_saves_manager.capture.media_trigger import schedule_media
from ig_saves_manager.capture.progress import TelegramProgress
from ig_saves_manager.capture.state import (
    _authorized,
    _clear_pending,
    _format_result,
    _get_cached_collections_sync,
    _invalidate_collection_cache,
    _override_assign_sync,
    _run_ingest,
    DRY_RUN,
    pending,
)


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not _authorized(update):
        return

    chat_id = query.message.chat_id
    data = query.data or ""
    state = pending.get(chat_id)

    async def finish_text(text: str):
        try:
            await query.edit_message_text(text)
        except Exception:
            await query.message.reply_text(text)

    # Cancel
    if data == "x":
        _clear_pending(chat_id)
        await finish_text("Cancelled.")
        return

    # Change collection (override an auto-classified post)
    if data == "chg":
        if DRY_RUN:
            await finish_text("DRY RUN — override not available in dry-run mode.")
            return
        if not state or not state.get("pk"):
            await finish_text("Nothing to change. Send a link again.")
            return
        state["mode"] = "override"
        colls = await asyncio.to_thread(_get_cached_collections_sync)
        markup = build_collection_keyboard(colls, page=0, include_new=False)
        try:
            await query.edit_message_reply_markup(reply_markup=markup)
        except Exception:
            pass
        return

    # Paging
    if data.startswith("p:"):
        if not state or not state.get("url"):
            await finish_text("Nothing pending. Send a link again.")
            return
        page = int(data.split(":", 1)[1])
        include_new = state.get("mode") != "override"
        colls = await asyncio.to_thread(_get_cached_collections_sync)
        markup = build_collection_keyboard(colls, page=page, include_new=include_new)
        try:
            await query.edit_message_reply_markup(reply_markup=markup)
        except Exception:
            pass
        return

    # New collection (prompt for name)
    if data == "n":
        if not state or not state.get("url"):
            await finish_text("Nothing pending. Send a link again.")
            return
        state["awaiting"] = "new_name"
        await finish_text("Send the new collection name (or /cancel).")
        return

    # Search collections (prompt for query)
    if data == "search":
        if not state or not state.get("url"):
            await finish_text("Nothing pending. Send a link again.")
            return
        state["awaiting"] = "search"
        await finish_text("Type a collection name to search (or /cancel).")
        return

    # Show all collections again
    if data == "showall":
        if not state or not state.get("url"):
            await finish_text("Nothing pending. Send a link again.")
            return
        include_new = state.get("mode") != "override"
        colls = await asyncio.to_thread(_get_cached_collections_sync)
        markup = build_collection_keyboard(colls, page=0, include_new=include_new)
        try:
            await query.edit_message_text("Where should this go?", reply_markup=markup)
        except Exception:
            await query.message.reply_text("Where should this go?", reply_markup=markup)
        return

    # Choose collection by id
    if data.startswith("c:"):
        coll_id = data[2:]
        if not state:
            await finish_text("Nothing pending. Send a link again.")
            return
        if state.get("mode") == "override" and state.get("pk"):
            if DRY_RUN:
                _clear_pending(chat_id)
                await finish_text("DRY RUN — would move to that collection (no DB write).")
                return
            name = await asyncio.to_thread(_override_assign_sync, state["pk"], coll_id)
            _clear_pending(chat_id)
            await finish_text(f"Moved to {name}" if name else "That collection no longer exists.")
            return
        if not state.get("url"):
            await finish_text("Nothing pending. Send a link again.")
            return
        print(
            f"[telegram] ingest starting chat={chat_id} url={state['url']} "
            f"collection_id={coll_id}",
            flush=True,
        )
        # Reuses the keyboard message, so editing it also clears the buttons.
        progress = TelegramProgress(query.message, header="Saving your link")
        result = await _run_ingest(
            state["url"],
            collection_id=coll_id,
            chat_id=chat_id,
            message_id=query.message.message_id,
            on_progress=progress.notify,
        )
        _clear_pending(chat_id)
        _invalidate_collection_cache()
        print(
            f"[telegram] ingest finished chat={chat_id} ok={result.ok} "
            f"pk={result.pk} collection={result.collection_name!r} error={result.error!r}",
            flush=True,
        )
        await progress.finish(_format_result(result))
        schedule_media(result, progress)
        return
