"""Capture process main entry point: Telegram bot + HTTP API."""
import argparse
import asyncio
import sys

from starlette.applications import Starlette
from starlette.routing import Route
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
)
import uvicorn

from ig_saves_manager import agent
from ig_saves_manager.capture.api import (
    http_healthz,
    http_collections_get,
    http_collections_post,
    http_ingest,
)
from ig_saves_manager.capture.bot import (
    cmd_cancel,
    cmd_collections,
    cmd_start,
    handle_message,
)
from ig_saves_manager.capture.callbacks import handle_callback
from ig_saves_manager.capture.config import (
    validate as _validate_env,
    CAPTURE_HOST,
    CAPTURE_PORT,
    TELEGRAM_BOT_TOKEN,
)
from ig_saves_manager.capture.state import DRY_RUN
from ig_saves_manager.instagram_access import authenticated_fallback_configured


async def handle_telegram_error(update: object, context):
    """Surface polling and handler failures without logging update contents."""
    error = context.error
    print(
        "[telegram] update failed "
        f"type={type(error).__name__} detail={error}",
        file=sys.stderr,
        flush=True,
    )


async def main():
    _validate_env()

    fallback = "configured (lazy)" if authenticated_fallback_configured() else "missing"
    print(f"Instagram: public-first; authenticated fallback {fallback}")

    llm_ok, llm_msg = agent.ping()
    print(f"LLM: {'✓' if llm_ok else '✗'} {llm_msg}")

    tg_app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    tg_app.add_handler(CommandHandler("start", cmd_start))
    tg_app.add_handler(CommandHandler("help", cmd_start))
    tg_app.add_handler(CommandHandler("collections", cmd_collections))
    tg_app.add_handler(CommandHandler("cancel", cmd_cancel))
    tg_app.add_handler(CallbackQueryHandler(handle_callback))
    tg_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    tg_app.add_error_handler(handle_telegram_error)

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

    # Started explicitly rather than via `async with tg_app`, because that context
    # manager shuts the bot down on exit and the bot must outlive server.serve().
    telegram_ok = False
    try:
        await tg_app.initialize()
        await tg_app.start()
        if tg_app.updater:
            await tg_app.updater.start_polling()
        telegram_ok = True
    except Exception as exc:
        print(f"[telegram] startup failed — continuing without bot: {exc}", file=sys.stderr, flush=True)
        try:
            await tg_app.shutdown()
        except Exception:
            pass

    mode_label = "DRY RUN — " if DRY_RUN else ""
    tg_label = "Telegram bot + HTTP" if telegram_ok else "HTTP only (Telegram offline)"
    print(f"{mode_label}Capture running — {tg_label} on {CAPTURE_HOST}:{CAPTURE_PORT}")
    try:
        await server.serve()
    finally:
        if telegram_ok:
            try:
                if tg_app.updater:
                    await tg_app.updater.stop()
                await tg_app.stop()
            finally:
                await tg_app.shutdown()


def run() -> None:
    parser = argparse.ArgumentParser(description="Capture process")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and classify but write nothing to DB")
    args = parser.parse_args()
    global DRY_RUN
    DRY_RUN = args.dry_run
    if DRY_RUN:
        print("DRY RUN MODE — no database writes will occur.")
    asyncio.run(main())


if __name__ == "__main__":
    run()
