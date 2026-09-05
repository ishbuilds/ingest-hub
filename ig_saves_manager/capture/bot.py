"""Telegram message handlers."""
import asyncio

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from ig_saves_manager import agent
from ig_saves_manager.capture.keyboards import build_collection_keyboard, build_search_results_keyboard
from ig_saves_manager.capture.media_trigger import schedule_media
from ig_saves_manager.capture.state import (
    _authorized,
    _clear_pending,
    _format_result,
    _get_cached_collections_sync,
    _run_ingest,
    _search_collections_sync,
    DRY_RUN,
    pending,
)
from ig_saves_manager.ingest.pipeline import parse_instagram_url


HELP_NO_URL = (
    "Send an Instagram post/reel link.\n\n"
    "I'll extract the URL and either auto-file it by topic or let you pick a collection."
)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    print("[telegram] received authorized /start or /help", flush=True)
    await update.message.reply_text(
        "Send an Instagram post/reel link.\n"
        "• Link only → auto-filed by topic (tap Change collection to override)\n"
        "• Use the buttons to pick or search collections\n\n"
        "Commands: /collections · /cancel · /help"
    )


async def cmd_collections(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    colls = await asyncio.to_thread(_get_cached_collections_sync)
    if not colls:
        await update.message.reply_text("No collections yet.")
        return
    lines = [f"{i + 1}. {c['name']} ({c['post_count']})" for i, c in enumerate(colls)]
    await update.message.reply_text("\n".join(lines))


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    chat_id = update.effective_chat.id
    _clear_pending(chat_id)
    await update.message.reply_text("Cancelled.")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    chat_id = update.effective_chat.id
    text = update.message.text or ""
    print(
        "[telegram] received authorized text message "
        f"msg={text!r} "
        f"has_instagram_url={parse_instagram_url(text) is not None}",
        flush=True,
    )
    state = pending.get(chat_id)

    # A) Awaiting new collection name
    if state and state.get("awaiting") == "new_name":
        name = text.strip()
        url = state.get("url")
        if not url:
            _clear_pending(chat_id)
            await update.message.reply_text("Something went wrong. Send the link again.")
            return
        if not name:
            await update.message.reply_text("Send a collection name, or /cancel")
            return
        result = await _run_ingest(
            url,
            collection_name=name,
            create_collection=True,
            chat_id=chat_id,
            message_id=update.message.message_id,
        )
        _clear_pending(chat_id)
        schedule_media(result)
        await update.message.reply_text(_format_result(result))
        return

    # B) Awaiting collection search query
    if state and state.get("awaiting") == "search":
        query = text.strip()
        if not query:
            await update.message.reply_text("Type a collection name to search, or /cancel")
            return
        matches = await asyncio.to_thread(_search_collections_sync, query)
        if not matches:
            await update.message.reply_text(
                f'No collections matching "{query}". Try again, or use 📋 Show all.',
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔍 Search again", callback_data="search")],
                    [InlineKeyboardButton("📋 Show all", callback_data="showall")],
                    [InlineKeyboardButton("Cancel", callback_data="x")],
                ]),
            )
            return
        include_new = state.get("mode") != "override"
        markup = build_search_results_keyboard(matches, include_new=include_new)
        await update.message.reply_text(
            f'Found {len(matches)} collection(s) matching "{query}". Pick one:',
            reply_markup=markup,
        )
        return

    # C) Normal path: extract URL
    url = parse_instagram_url(text)
    if not url:
        await update.message.reply_text(HELP_NO_URL)
        return

    # D) URL only → auto-classify via LLM, or ask user if LLM unavailable
    if not agent.is_configured():
        pending[chat_id] = {"url": url, "name": None, "awaiting": None, "message_id": None}
        colls = await asyncio.to_thread(_get_cached_collections_sync)
        markup = build_collection_keyboard(colls, page=0, include_new=True)
        msg = await update.message.reply_text("Where should this go?", reply_markup=markup)
        pending[chat_id]["message_id"] = msg.message_id
        return

    result = await _run_ingest(
        url,
        chat_id=chat_id,
        message_id=update.message.message_id,
    )
    schedule_media(result)
    if not result.ok:
        await update.message.reply_text(_format_result(result))
        return

    if result.dry_run:
        await update.message.reply_text(_format_result(result))
        return

    pending[chat_id] = {
        "url": url,
        "name": None,
        "awaiting": None,
        "message_id": None,
        "mode": "override",
        "pk": result.pk,
    }
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("Change collection", callback_data="chg")]
    ])
    msg = await update.message.reply_text(_format_result(result), reply_markup=keyboard)
    pending[chat_id]["message_id"] = msg.message_id
