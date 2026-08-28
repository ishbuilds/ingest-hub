"""capture.py — Telegram bot + HTTP API for URL capture.

One long-running asyncio process:
  - Telegram polling for DM-based URL capture
  - HTTP :8787 for iOS Shortcut / API access

Instagram media lookup is public-first. Session authentication is initialized
lazily only when public access fails.
"""
import asyncio
import os
import sys
import time

from dotenv import load_dotenv

load_dotenv()

# ── Env validation ─────────────────────────────────────────────────────────────

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_ALLOWED_CHAT_ID_RAW = os.environ.get("TELEGRAM_ALLOWED_CHAT_ID", "")
INGEST_TOKEN = os.environ.get("INGEST_TOKEN", "")
INSTAGRAM_SESSION_ID = os.environ.get("INSTAGRAM_SESSION_ID", "")
DATABASE_URL = os.environ.get("DATABASE_URL", "")
CAPTURE_HOST = os.environ.get("CAPTURE_HOST", "0.0.0.0")
CAPTURE_PORT = int(os.environ.get("CAPTURE_PORT", "8787"))

_missing = [
    k for k, v in {
        "TELEGRAM_BOT_TOKEN": TELEGRAM_BOT_TOKEN,
        "TELEGRAM_ALLOWED_CHAT_ID": TELEGRAM_ALLOWED_CHAT_ID_RAW,
        "INGEST_TOKEN": INGEST_TOKEN,
        "INSTAGRAM_SESSION_ID": INSTAGRAM_SESSION_ID,
        "DATABASE_URL": DATABASE_URL,
    }.items() if not v
]
if _missing:
    print(f"Missing required env vars: {', '.join(_missing)}", file=sys.stderr)
    sys.exit(1)

TELEGRAM_ALLOWED_CHAT_ID = int(TELEGRAM_ALLOWED_CHAT_ID_RAW)

# Imports that need env vars
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.requests import Request
from starlette.responses import JSONResponse
import uvicorn

from db import get_conn
from ig_collections import (
    list_collections,
    get_by_name,
    search_collections,
    create_collection,
    get_collection,
    assign_post,
    remove_assignments_by_source,
)
from ingest import ingest_instagram_url, parse_instagram_url
from instagram_access import authenticated_fallback_configured
from agent import is_configured, ping as agent_ping
import agent


# ── Media worker background trigger ───────────────────────────────────────────

async def _trigger_media_worker(post_pk: int) -> None:
    """Fire-and-forget: process and store all media for one post in the background.

    Called after every successful ingest so images are persisted to MinIO
    immediately without blocking the Telegram reply or HTTP response.
    Errors are logged but never propagated — media failure does not affect ingest.
    """
    try:
        from media_worker import process_post_media
        stats = await asyncio.to_thread(process_post_media, post_pk)
        print(
            f"[media] pk={post_pk} "
            f"uploaded={stats.images_uploaded} "
            f"skipped={stats.images_skipped_existing} "
            f"failures={stats.image_failures} "
            f"refreshes={stats.refreshes_succeeded}/{stats.refreshes_attempted}"
        )
    except Exception as exc:
        print(f"[media] pk={post_pk} worker error: {exc}")


def _schedule_media(result) -> None:
    """Schedule media worker for a successful non-dry-run ingest result."""
    if result.ok and not result.dry_run and result.pk:
        asyncio.create_task(_trigger_media_worker(result.pk))

# ── Dry-run flag (set from --dry-run CLI arg in __main__) ───────────────────────

DRY_RUN = False

# ── In-memory state (single-user bot) ──────────────────────────────────────────

pending: dict[int, dict] = {}
# chat_id -> {"url": str | None, "name": str | None,
#             "awaiting": None | "new_name", "message_id": int | None}

PAGE_SIZE = 8  # collections per page in the inline keyboard

# ── Helpers ───────────────────────────────────────────────────────────────────


def _authorized(update: Update) -> bool:
    chat_id = update.effective_chat.id if update.effective_chat else None
    user_id = update.effective_user.id if update.effective_user else None
    allowed = chat_id == TELEGRAM_ALLOWED_CHAT_ID or user_id == TELEGRAM_ALLOWED_CHAT_ID
    if not allowed:
        print("[telegram] ignored update from unauthorized chat/user", flush=True)
    return allowed


def _media_type_label(media_type: int | None) -> str:
    return {1: "Photo", 2: "Reel", 8: "Carousel"}.get(media_type, "Post")


def _format_result(result) -> str:
    if not result.ok:
        return result.error or "Something went wrong"
    label = _media_type_label(result.media_type)
    ig_url = f"https://www.instagram.com/reel/{result.code}/" if result.code else ""
    if result.already_existed:
        prefix = f"Already in {result.collection_name} (updated)"
    elif result.created_collection:
        prefix = f"Created {result.collection_name} and saved"
    else:
        prefix = f"Saved to {result.collection_name}"
    text = f"{prefix}\n@{result.author_username} · {label} · {result.code}\n{ig_url}"
    if result.dry_run:
        text = f"DRY RUN — {text}"
        if result.reasoning:
            text += f"\n\nWhy: {result.reasoning}"
    return text


# ── Keyboard + state helpers ───────────────────────────────────────────────────


def _clear_pending(chat_id: int) -> None:
    pending.pop(chat_id, None)


# ── Collection cache (in-memory, TTL-based) ────────────────────────────────────

_collection_cache: list[dict] | None = None
_collection_cache_ts: float = 0
COLLECTION_CACHE_TTL = int(os.environ.get("COLLECTION_CACHE_TTL", "60"))


def _get_cached_collections_sync() -> list[dict]:
    """Return cached collection list, refreshing from DB on TTL expiry."""
    global _collection_cache, _collection_cache_ts
    now = time.monotonic()
    if _collection_cache is not None and (now - _collection_cache_ts) < COLLECTION_CACHE_TTL:
        return _collection_cache
    conn = get_conn()
    try:
        _collection_cache = list_collections(conn)
        _collection_cache_ts = now
        return _collection_cache
    finally:
        conn.close()


def _invalidate_collection_cache() -> None:
    """Drop the cache so the next read refreshes from DB."""
    global _collection_cache
    _collection_cache = None


def _get_by_name_sync(name: str) -> dict | None:
    """Look up a collection by name, checking the cache first."""
    colls = _get_cached_collections_sync()
    target = name.strip().lower()
    for c in colls:
        if c["name"].strip().lower() == target:
            return c
    # Fallback: DB in case cache is stale
    conn = get_conn()
    try:
        return get_by_name(conn, name)
    finally:
        conn.close()


def _search_collections_sync(query: str) -> list[dict]:
    """Search collections by name substring (case-insensitive)."""
    conn = get_conn()
    try:
        return search_collections(conn, query)
    finally:
        conn.close()


def build_collection_keyboard(
    colls: list[dict], page: int = 0, include_new: bool = True
) -> InlineKeyboardMarkup:
    """Build a paginated inline keyboard for collection selection.

    2 buttons per row, PAGE_SIZE collections per page.
    Last row: ➕ New | Cancel (New omitted when include_new is False).
    Pagination row if needed.
    """
    total_pages = max(1, (len(colls) + PAGE_SIZE - 1) // PAGE_SIZE)
    if page < 0:
        page = 0
    if page >= total_pages:
        page = total_pages - 1

    start = page * PAGE_SIZE
    page_colls = colls[start : start + PAGE_SIZE]

    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for c in page_colls:
        label = c["name"]
        if len(label) > 30:
            label = label[:27] + "..."
        row.append(InlineKeyboardButton(label, callback_data=f"c:{c['id']}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    # Pagination row
    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("◀", callback_data=f"p:{page - 1}"))
        nav.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="p:0"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton("▶", callback_data=f"p:{page + 1}"))
        rows.append(nav)

    # Search + New + Cancel
    action_row = [InlineKeyboardButton("🔍 Search", callback_data="search")]
    if include_new:
        action_row.append(InlineKeyboardButton("➕ New", callback_data="n"))
    action_row.append(InlineKeyboardButton("Cancel", callback_data="x"))
    rows.append(action_row)
    return InlineKeyboardMarkup(rows)


def build_search_results_keyboard(
    results: list[dict], *, include_new: bool = True
) -> InlineKeyboardMarkup:
    """Build a keyboard from a filtered list of collections.

    Shows up to PAGE_SIZE results, plus Search again / Show all / New / Cancel.
    """
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for c in results[:PAGE_SIZE]:
        label = c["name"]
        if len(label) > 30:
            label = label[:27] + "..."
        row.append(InlineKeyboardButton(label, callback_data=f"c:{c['id']}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    action_row = [InlineKeyboardButton("🔍 Search again", callback_data="search")]
    if include_new:
        action_row.append(InlineKeyboardButton("➕ New", callback_data="n"))
    action_row.append(InlineKeyboardButton("📋 Show all", callback_data="showall"))
    rows.append(action_row)
    rows.append([InlineKeyboardButton("Cancel", callback_data="x")])
    return InlineKeyboardMarkup(rows)


async def _run_ingest(
    url: str,
    *,
    collection_id: str | None = None,
    collection_name: str | None = None,
    create_collection: bool = False,
    chat_id: int | None = None,
    message_id: int | None = None,
):
    return await asyncio.to_thread(
        ingest_instagram_url,
        url,
        collection_id=collection_id,
        collection_name=collection_name,
        create_collection=create_collection,
        source="telegram",
        telegram_chat_id=chat_id,
        telegram_message_id=message_id,
        dry_run=DRY_RUN,
    )


def _override_assign_sync(post_pk: int, collection_id: str) -> str | None:
    """Move an auto-classified post to a user-chosen collection.

    Removes prior 'llm_auto' memberships, then assigns the chosen one.
    Returns the collection name, or None if it no longer exists.
    """
    conn = get_conn()
    try:
        coll = get_collection(conn, collection_id)
        if not coll:
            return None
        remove_assignments_by_source(conn, post_pk, "llm_auto")
        assign_post(conn, post_pk, collection_id, "telegram")
        conn.commit()
        return coll["name"]
    finally:
        conn.close()


# ── Telegram handlers ──────────────────────────────────────────────────────────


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


HELP_NO_URL = (
    "Send an Instagram post/reel link.\n\n"
    "I'll extract the URL and either auto-file it by topic or let you pick a collection."
)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    chat_id = update.effective_chat.id
    text = update.message.text or ""
    print(
        "[telegram] received authorized text message "
        f"has_instagram_url={parse_instagram_url(text) is not None}",
        flush=True,
    )
    state = pending.get(chat_id)

    # ── A) Awaiting new collection name ────────────────────────────────────────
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
        await update.message.reply_text(_format_result(result))
        return

    # ── B) Awaiting collection search query ────────────────────────────────────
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

    # ── C) Normal path: extract URL ────────────────────────────────────────────
    url = parse_instagram_url(text)
    if not url:
        await update.message.reply_text(HELP_NO_URL)
        return

    # Trailing text after the URL is ignored; collection selection is done via buttons.

    # ── D) URL only → auto-classify via LLM, or ask user if LLM unavailable ─────
    if not is_configured():
        # No LLM → prompt upfront rather than silently filing to Inbox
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
    _schedule_media(result)
    if not result.ok:
        await update.message.reply_text(_format_result(result))
        return

    # In dry-run, just show the result (no Change button — nothing in DB to override)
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


# ── Callback handler (inline keyboard) ─────────────────────────────────────────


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

    # ── Cancel ──────────────────────────────────────────────────────────────────
    if data == "x":
        _clear_pending(chat_id)
        await finish_text("Cancelled.")
        return

    # ── Change collection (override an auto-classified post) ────────────────────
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

    # ── Paging ──────────────────────────────────────────────────────────────────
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

    # ── New collection (prompt for name) ────────────────────────────────────────
    if data == "n":
        if not state or not state.get("url"):
            await finish_text("Nothing pending. Send a link again.")
            return
        state["awaiting"] = "new_name"
        await finish_text("Send the new collection name (or /cancel).")
        return

    # ── Search collections (prompt for query) ───────────────────────────────────
    if data == "search":
        if not state or not state.get("url"):
            await finish_text("Nothing pending. Send a link again.")
            return
        state["awaiting"] = "search"
        await finish_text("Type a collection name to search (or /cancel).")
        return

    # ── Show all collections again ──────────────────────────────────────────────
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

    # ── Choose collection by id ─────────────────────────────────────────────────
    if data.startswith("c:"):
        coll_id = data[2:]
        if not state:
            await finish_text("Nothing pending. Send a link again.")
            return
        # Override: post already saved, just move it to the chosen collection.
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
        result = await _run_ingest(
            state["url"],
            collection_id=coll_id,
            chat_id=chat_id,
            message_id=query.message.message_id,
        )
        _clear_pending(chat_id)
        _schedule_media(result)
        await finish_text(_format_result(result))
        return


# ── HTTP handlers ──────────────────────────────────────────────────────────────


def _check_auth(request: Request) -> bool:
    return request.headers.get("Authorization", "") == f"Bearer {INGEST_TOKEN}"


async def http_healthz(request: Request):
    return JSONResponse({"ok": True})


async def http_collections_get(request: Request):
    if not _check_auth(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    conn = get_conn()
    try:
        colls = list_collections(conn)
    finally:
        conn.close()
    return JSONResponse(
        {
            "collections": [
                {
                    "id": c["id"],
                    "name": c["name"],
                    "slug": c["slug"],
                    "is_system": c["is_system"],
                    "post_count": c["post_count"],
                }
                for c in colls
            ]
        }
    )


async def http_collections_post(request: Request):
    if not _check_auth(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    name = body.get("name")
    if not name or not str(name).strip():
        return JSONResponse({"error": "name required"}, status_code=400)
    conn = get_conn()
    try:
        existing = get_by_name(conn, name)
        if existing:
            return JSONResponse(
                {"id": existing["id"], "name": existing["name"], "slug": existing["slug"]},
                status_code=200,
            )
        try:
            coll = create_collection(conn, name)
            conn.commit()
        except ValueError as e:
            conn.rollback()
            return JSONResponse({"error": str(e)}, status_code=400)
        return JSONResponse(
            {"id": coll["id"], "name": coll["name"], "slug": coll["slug"]},
            status_code=201,
        )
    finally:
        conn.close()


async def http_ingest(request: Request):
    if not _check_auth(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    url = body.get("url")
    if not url:
        return JSONResponse({"error": "url required"}, status_code=400)

    collection_id = body.get("collection_id")
    collection_name = body.get("collection_name")
    create_coll = body.get("create_collection", False)
    dry = body.get("dry_run", DRY_RUN)

    result = await asyncio.to_thread(
        ingest_instagram_url,
        url,
        collection_id=collection_id,
        collection_name=collection_name,
        create_collection=create_coll,
        source="api",
        dry_run=dry,
    )
    _schedule_media(result)

    if not result.ok:
        err = result.error or "Unknown error"
        if "Could not read" in err or "Unknown collection" in err:
            return JSONResponse({"ok": False, "error": err, "dry_run": result.dry_run}, status_code=400)
        return JSONResponse({"ok": False, "error": err, "dry_run": result.dry_run}, status_code=502)

    resp = {
        "ok": True,
        "job_id": result.job_id,
        "pk": result.pk,
        "code": result.code,
        "already_existed": result.already_existed,
        "created_collection": result.created_collection,
        "dry_run": result.dry_run,
        "collection": {
            "id": result.collection_id,
            "name": result.collection_name,
            "slug": result.collection_slug,
        },
    }
    if result.dry_run:
        resp["dry_run_data"] = result.dry_run_data
    return JSONResponse(resp)


async def handle_telegram_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    """Surface polling and handler failures without logging update contents."""
    error = context.error
    print(
        "[telegram] update failed "
        f"type={type(error).__name__} detail={error}",
        file=sys.stderr,
        flush=True,
    )


# ── Main ──────────────────────────────────────────────────────────────────────


async def main():
    # Public GraphQL is always tried first. Authentication is initialized
    # lazily only when a post is unavailable publicly.
    fallback = "configured (lazy)" if authenticated_fallback_configured() else "missing"
    print(f"Instagram: public-first; authenticated fallback {fallback}")

    # LLM status
    llm_ok, llm_msg = agent_ping()
    print(f"LLM: {'✓' if llm_ok else '✗'} {llm_msg}")

    # Telegram
    tg_app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    tg_app.add_handler(CommandHandler("start", cmd_start))
    tg_app.add_handler(CommandHandler("help", cmd_start))
    tg_app.add_handler(CommandHandler("collections", cmd_collections))
    tg_app.add_handler(CommandHandler("cancel", cmd_cancel))
    tg_app.add_handler(CallbackQueryHandler(handle_callback))
    tg_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    tg_app.add_error_handler(handle_telegram_error)

    # HTTP
    starlette_app = Starlette(
        routes=[
            Route("/v1/healthz", http_healthz, methods=["GET"]),
            Route("/v1/collections", http_collections_get, methods=["GET"]),
            Route("/v1/collections", http_collections_post, methods=["POST"]),
            Route("/v1/ingest", http_ingest, methods=["POST"]),
        ]
    )
    config = uvicorn.Config(
        starlette_app, host=CAPTURE_HOST, port=CAPTURE_PORT, log_level="warning"
    )
    server = uvicorn.Server(config)

    async with tg_app:
        await tg_app.start()
        if tg_app.updater:
            await tg_app.updater.start_polling()
        mode_label = "DRY RUN — " if DRY_RUN else ""
        print(f"{mode_label}Capture running — Telegram bot + HTTP on {CAPTURE_HOST}:{CAPTURE_PORT}")
        await server.serve()
        if tg_app.updater:
            await tg_app.updater.stop()
        await tg_app.stop()


if __name__ == "__main__":
    import argparse as _argparse

    _p = _argparse.ArgumentParser(description="Capture process")
    _p.add_argument("--dry-run", action="store_true", help="Fetch and classify but write nothing to DB")
    _a = _p.parse_args()
    DRY_RUN = _a.dry_run
    if DRY_RUN:
        print("DRY RUN MODE — no database writes will occur.")
    asyncio.run(main())
