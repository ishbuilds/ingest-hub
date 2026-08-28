"""agent.tools — Tool registry shared by LLM (non-deterministic) and
ingest/capture (deterministic) flows.

Each tool is `@tool`-decorated so LangChain can offer it to the model,
and is also importable as a plain Python function for direct calls.

All DB I/O opens a short-lived psycopg connection (no shared state).
"""
from __future__ import annotations

import json
from uuid import UUID

from langchain_core.tools import tool

from ig_saves_manager.db import get_conn
from ig_saves_manager.collections import (
    assign_post as _assign_post,
    create_collection as _create_collection,
    get_by_name as _get_by_name,
    list_collections as _list_collections,
)


# Membership-source allow-list (mirrors the spec).
_VALID_SOURCES = frozenset({"telegram", "ios_shortcut", "api", "llm_auto", "ig_backfill"})


# Module-level flag toggled by ingest.py's `--dry-run` path so write
# tools no-op with simulated responses. Read-only tools are unchanged.
DRY_RUN: bool = False


def set_dry_run(value: bool) -> None:
    """Toggle dry-run mode for write tools. Thread-unsafe on purpose."""
    global DRY_RUN
    DRY_RUN = value


@tool
def list_candidate_collections() -> list[dict]:
    """Return all non-system collections ordered by recency.

    Each entry: {"id", "name", "slug", "last_used_at", "post_count"}.
    System collections (Inbox, Instagram Saves) are excluded because
    the agent should pick a curated collection.
    """
    conn = get_conn()
    try:
        all_cols = _list_collections(conn)
        return [c for c in all_cols if not c.get("is_system")]
    finally:
        conn.close()


@tool
def lookup_collection_by_name(name: str) -> dict:
    """Look up a collection by exact case-insensitive name.

    Returns {"found": True, "id", "name", "slug"} on hit, else
    {"found": False}. Use this to verify a name before picking it.
    """
    name = (name or "").strip()
    if not name:
        return {"found": False, "error": "empty name"}
    conn = get_conn()
    try:
        row = _get_by_name(conn, name)
    finally:
        conn.close()
    if not row:
        return {"found": False}
    return {
        "found": True,
        "id": row["id"],
        "name": row["name"],
        "slug": row["slug"],
        "is_system": row.get("is_system", False),
    }


def _stub_id(name: str) -> str:
    """Stable deterministic pseudo-id used for dry-run responses."""
    import hashlib
    return "sim-" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:12]


@tool
def request_create_collection(name: str, description: str = "") -> dict:
    """Create a new collection (idempotent — returns existing if name matches).

    Name must be 1–40 chars. On collision with a different name, an
    auto-suffixed slug is generated. Returns the collection record.
    In dry-run mode this returns a simulated response without writing.
    """
    name = (name or "").strip()
    if not name:
        return {"created": False, "error": "empty name"}
    if len(name) > 40:
        return {"created": False, "error": "name longer than 40 chars"}
    if DRY_RUN:
        return {
            "created": True,
            "simulated": True,
            "id": _stub_id(name),
            "name": name,
            "slug": "(simulated)",
            "is_system": False,
        }
    conn = get_conn()
    try:
        row = _create_collection(conn, name, description or None)
        conn.commit()
    except ValueError as e:
        return {"created": False, "error": str(e)}
    finally:
        conn.close()
    return {
        "created": True,
        "id": row["id"],
        "name": row["name"],
        "slug": row["slug"],
        "is_system": row.get("is_system", False),
    }


@tool
def assign_post(post_pk: int, collection_id: str, source: str) -> dict:
    """Attach a saved_post to a collection.

    Source must be one of: telegram, ios_shortcut, api, llm_auto, ig_backfill.
    Idempotent — re-assigning the same (post, collection) is a no-op.
    In dry-run mode this returns a simulated response without writing.
    """
    if source not in _VALID_SOURCES:
        return {"inserted": False, "error": f"invalid source: {source!r}"}
    if DRY_RUN:
        return {
            "inserted": True,
            "simulated": True,
            "post_pk": post_pk,
            "collection_id": collection_id if not isinstance(collection_id, UUID) else str(collection_id),
            "source": source,
        }
    try:
        uuid_id = UUID(collection_id) if isinstance(collection_id, str) else collection_id
    except (ValueError, TypeError):
        return {"inserted": False, "error": "collection_id is not a valid UUID"}
    conn = get_conn()
    try:
        inserted = _assign_post(conn, post_pk, uuid_id, source)
        conn.commit()
    finally:
        conn.close()
    return {"inserted": inserted, "post_pk": post_pk, "collection_id": str(uuid_id), "source": source}


ALL_TOOLS = [
    list_candidate_collections,
    lookup_collection_by_name,
    request_create_collection,
    assign_post,
]


def run_tool(name: str, args: dict) -> dict:
    """Direct (non-LLM) tool invocation by tool name.

    Lets deterministic callers reuse the same tool surface without
    rebuilding a tool-calling agent loop.
    """
    for t in ALL_TOOLS:
        if t.name == name:
            out = t.invoke(args)
            if isinstance(out, str):
                try:
                    return json.loads(out)
                except (ValueError, TypeError):
                    return {"raw": out}
            return out
    return {"error": f"unknown tool: {name}"}
