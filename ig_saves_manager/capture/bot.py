"""Telegram message handlers."""
import asyncio

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from ig_saves_manager import agent
from ig_saves_manager.capture.keyboards import build_collection_keyboard, build_search_results_keyboard
from ig_saves_manager.capture.media_trigger import schedule_media, schedule_social_media
from ig_saves_manager.capture.progress import TelegramProgress
from ig_saves_manager.capture.state import (
    _authorized,
    _clear_pending,
    _format_result,
    _get_cached_collections_sync,
    _run_ingest,
    _run_ingest_social,
    _run_ingest_web,
    _search_collections_sync,
    DRY_RUN,
    pending,
)
from ig_saves_manager.ingest.pipeline import parse_instagram_url
from ig_saves_manager.ingest.social import parse_social_url
from ig_saves_manager.ingest.webclip import parse_web_url


HELP_NO_URL = (
    "Send a link to save it to your archive:\n\n"
    "• Instagram post/reel → auto-filed by topic\n"
    "• X (twitter) post or thread → saved to your social archive\n"
    "• Threads post → saved to your social archive\n"
    "• Any other web link → full article extracted and clipped\n\n"
    "Commands: /collections · /cancel · /help"
)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    print("[telegram] received authorized /start or /help", flush=True)
    await update.message.reply_text(
        "Send a link to save it to your archive:\n"
        "• Instagram post/reel → auto-filed by topic (tap Change collection to override)\n"
        "• X (twitter) post or thread → saved to your social archive\n"
        "• Threads post → saved to your social archive\n\n"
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
        print(f"[telegram] ingest starting chat={chat_id} url={url} new_collection={name!r}", flush=True)
        status = await update.message.reply_text(f"Saving to new collection {name}\n\n⏳ Reading link…")
        progress = TelegramProgress(status, header=f"Saving to new collection {name}")
        result = await _run_ingest(
            url,
            collection_name=name,
            create_collection=True,
            chat_id=chat_id,
            message_id=update.message.message_id,
            on_progress=progress.notify,
        )
        _clear_pending(chat_id)
        print(
            f"[telegram] ingest finished chat={chat_id} ok={result.ok} "
            f"pk={result.pk} collection={result.collection_name!r} error={result.error!r}",
            flush=True,
        )
        await progress.finish(_format_result(result))
        schedule_media(result, progress)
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
    social = parse_social_url(text)
    if social:
        url, platform = social
        print(
            f"[telegram] social ingest starting chat={chat_id} url={url} platform={platform}",
            flush=True,
        )
        status = await update.message.reply_text("Working on your link\n\n⏳ Reading link…")
        progress = TelegramProgress(status)
        result = await _run_ingest_social(
            url,
            chat_id=chat_id,
            message_id=update.message.message_id,
            on_progress=progress.notify,
        )
        print(
            f"[telegram] social ingest finished chat={chat_id} ok={result.ok} "
            f"platform={result.platform} count={result.post_count} error={result.error!r}",
            flush=True,
        )
        await progress.finish(_format_result(result))
        # Download images to Storj (videos stay as CDN URLs).
        schedule_social_media(result.platform, result.code, progress)
        return

    url = parse_instagram_url(text)
    if not url:
        # Not Instagram — check for a generic web URL to clip.
        web_url = parse_web_url(text)
        if web_url:
            print(
                f"[telegram] web clip starting chat={chat_id} url={web_url}",
                flush=True,
            )
            status = await update.message.reply_text(
                "Clipping web page\n\n⏳ Fetching article…"
            )
            progress = TelegramProgress(status, header="Clipping web page")
            result = await _run_ingest_web(
                web_url,
                chat_id=chat_id,
                message_id=update.message.message_id,
                on_progress=progress.notify,
            )
            print(
                f"[telegram] web clip finished chat={chat_id} ok={result.ok} "
                f"clip_id={result.code} error={result.error!r}",
                flush=True,
            )
            await progress.finish(_format_result(result))
            return

        print(f"[telegram] no URL in message chat={chat_id}", flush=True)
        await update.message.reply_text(HELP_NO_URL)
        return

    auto = agent.is_configured()
    print(
        f"[telegram] ingest starting chat={chat_id} url={url} "
        f"mode={'auto-classify' if auto else 'manual-pick'}",
        flush=True,
    )

    # D) URL only → auto-classify via LLM, or ask user if LLM unavailable
    if not auto:
        pending[chat_id] = {"url": url, "name": None, "awaiting": None, "message_id": None}
        colls = await asyncio.to_thread(_get_cached_collections_sync)
        markup = build_collection_keyboard(colls, page=0, include_new=True)
        msg = await update.message.reply_text("Where should this go?", reply_markup=markup)
        pending[chat_id]["message_id"] = msg.message_id
        return

    status = await update.message.reply_text("Working on your link\n\n⏳ Reading link…")
    progress = TelegramProgress(status)
    result = await _run_ingest(
        url,
        chat_id=chat_id,
        message_id=update.message.message_id,
        on_progress=progress.notify,
    )
    print(
        f"[telegram] ingest finished chat={chat_id} ok={result.ok} "
        f"pk={result.pk} collection={result.collection_name!r} error={result.error!r}",
        flush=True,
    )

    if not result.ok or result.dry_run:
        await progress.finish(_format_result(result))
        return

    pending[chat_id] = {
        "url": url,
        "name": None,
        "awaiting": None,
        "message_id": progress.message_id,
        "mode": "override",
        "pk": result.pk,
    }
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("Change collection", callback_data="chg")]
    ])
    await progress.finish(_format_result(result), reply_markup=keyboard)
    # Scheduled after finish() so the media line appends to the final text.
    schedule_media(result, progress)
