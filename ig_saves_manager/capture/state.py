"""Shared capture state and helper functions."""
from __future__ import annotations

import asyncio
import os
import sys
import time
from typing import Any

from telegram import Update

from ig_saves_manager.capture.config import (
    TELEGRAM_ALLOWED_CHAT_ID,
    CAPTURE_HOST,
    CAPTURE_PORT,
)
from ig_saves_manager.collections import (
    list_collections,
    get_by_name,
    search_collections,
    get_collection,
    assign_post,
    remove_assignments_by_source,
)
from ig_saves_manager.db import get_conn
from ig_saves_manager.ingest.pipeline import ingest_instagram_url, parse_instagram_url
from ig_saves_manager.ingest.social import ingest_social_url, parse_social_url
from ig_saves_manager.ingest.webclip import ingest_web_url, parse_web_url


DRY_RUN = False

pending: dict[int, dict] = {}
# chat_id -> {"url": str | None, "name": str | None,
#             "awaiting": None | "new_name" | "search", "message_id": int | None,
#             "mode": None | "override", "pk": int | None}

PAGE_SIZE = 8

_collection_cache: list[dict] | None = None
_collection_cache_ts: float = 0
COLLECTION_CACHE_TTL = int(os.environ.get("COLLECTION_CACHE_TTL", "60"))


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
    # Web clip ingestion.
    if result.platform == "web":
        if result.already_existed:
            prefix = "Already in archive (updated)"
        else:
            prefix = "Clipped from web"
        text = f"{prefix}\n{result.author_username} · Web\n{result.post_url or ''}"
        if result.dry_run:
            text = f"DRY RUN — {text}"
        return text
    # Social ingestion (X / Threads) — no IG code/reel URL.
    if result.platform in ("x", "threads"):
        label = "X" if result.platform == "x" else "Threads"
        count = result.post_count or 1
        if result.already_existed:
            prefix = f"Already in archive (updated) — {count} post(s)"
        else:
            prefix = f"Saved {count} post(s) from {label}"
        text = f"{prefix}\n@{result.author_username} · {label}\n{result.post_url or ''}"
        if result.dry_run:
            text = f"DRY RUN — {text}"
        return text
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


def _clear_pending(chat_id: int) -> None:
    pending.pop(chat_id, None)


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


def _override_assign_sync(post_pk: int, collection_id: str) -> str | None:
    """Move an auto-classified post to a user-chosen collection."""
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


async def _run_ingest(
    url: str,
    *,
    collection_id: str | None = None,
    collection_name: str | None = None,
    create_collection: bool = False,
    chat_id: int | None = None,
    message_id: int | None = None,
    on_progress=None,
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
        on_progress=on_progress,
    )


async def _run_ingest_social(
    url: str,
    *,
    chat_id: int | None = None,
    message_id: int | None = None,
    on_progress=None,
):
    """Telegram entry for X / Threads URLs — shares the progress flow."""
    return await asyncio.to_thread(
        ingest_social_url,
        url,
        source="telegram",
        telegram_chat_id=chat_id,
        telegram_message_id=message_id,
        dry_run=DRY_RUN,
        on_progress=on_progress,
    )


async def _run_ingest_web(
    url: str,
    *,
    chat_id: int | None = None,
    message_id: int | None = None,
    on_progress=None,
):
    """Telegram entry for generic web URLs — shares the progress flow."""
    return await asyncio.to_thread(
        ingest_web_url,
        url,
        source="telegram",
        telegram_chat_id=chat_id,
        telegram_message_id=message_id,
        dry_run=DRY_RUN,
        on_progress=on_progress,
    )
