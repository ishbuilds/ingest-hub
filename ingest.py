"""ingest.py — resolve an Instagram URL and upsert into the database.

Reusable by capture.py (Telegram + HTTP) and as a standalone CLI.
"""
import json
import os
import re
import sys
import argparse
import dataclasses
from uuid import UUID

from dotenv import load_dotenv

load_dotenv()

from db import get_conn, upsert_media, upsert_resources, build_media_row, build_resource_rows
from ig_collections import (
    get_collection,
    get_by_name,
    create_collection,
    assign_post,
    list_collections,
)
import agent

INSTAGRAM_SESSION_ID = os.environ.get("INSTAGRAM_SESSION_ID")

AUTO_SOURCE = "llm_auto"

# ── URL parsing ───────────────────────────────────────────────────────────────

_INSTAGRAM_URL_RE = re.compile(
    r"(https?://(?:www\.|m\.)?instagram\.com/(?:reel|reels|p|tv)/[A-Za-z0-9_-]+/?)",
    re.IGNORECASE,
)


def parse_instagram_url(text: str) -> str | None:
    """Extract the first Instagram post/reel/tv URL from free text.

    Accepts http/https, www/m/none subdomains, /reel /reels /p /tv paths,
    and ignores trailing query params.  Returns None if no match.
    """
    if not text:
        return None
    m = _INSTAGRAM_URL_RE.search(text)
    return m.group(1) if m else None


# ── Result ────────────────────────────────────────────────────────────────────


@dataclasses.dataclass
class IngestResult:
    ok: bool
    job_id: str | None = None
    pk: int | None = None
    code: str | None = None
    media_type: int | None = None
    author_username: str | None = None
    collection_id: str | None = None
    collection_name: str | None = None
    collection_slug: str | None = None
    created_collection: bool = False
    already_existed: bool = False
    error: str | None = None
    dry_run: bool = False
    dry_run_data: dict | None = None
    reasoning: str | None = None


# ── Instagram client (process-global, login once) ─────────────────────────────

_client = None


def set_client(client) -> None:
    """Set the shared instagrapi client (called by capture.py at startup)."""
    global _client
    _client = client


def _get_client():
    global _client
    if _client is None:
        if not INSTAGRAM_SESSION_ID:
            raise RuntimeError("INSTAGRAM_SESSION_ID not set")
        from instagrapi import Client

        cl = Client()
        cl.delay_range = [2, 5]
        cl.login_by_sessionid(INSTAGRAM_SESSION_ID)
        _client = cl
    return _client


# ── Ingest ────────────────────────────────────────────────────────────────────


def _media_text(media) -> str:
    """Build a compact text blob for LLM classification from a Media object."""
    parts = []
    caption = getattr(media, "caption_text", None)
    if caption:
        parts.append(caption)
    user = getattr(media, "user", None)
    username = getattr(user, "username", None) if user else None
    if username:
        parts.append(f"[author: @{username}]")
    return "\n".join(parts).strip()


def _dry_run_ingest(
    url: str,
    normalized_url: str,
    *,
    collection_id: str | UUID | None = None,
    collection_name: str | None = None,
    create_collection: bool = False,
    source: str,
    telegram_chat_id: int | None = None,
    telegram_message_id: int | None = None,
) -> IngestResult:
    """Dry-run path: fetch from Instagram + classify via LLM, but write nothing.

    Dumps the exact rows that would be inserted as JSON to stdout.
    """
    conn = get_conn()
    try:
        # ── Resolve collection (read-only, no creation) ───────────────────────────
        coll = None
        created_coll = False
        auto_classify = collection_id is None and collection_name is None

        if collection_id:
            coll = get_collection(conn, collection_id)
            if not coll:
                return IngestResult(
                    ok=False, dry_run=True, error="Unknown collection"
                )
        elif collection_name:
            coll = get_by_name(conn, collection_name)
            if not coll:
                if create_collection:
                    created_coll = True
                    # Simulated collection (not persisted)
                    coll = {"id": "(simulated)", "name": collection_name, "slug": "(simulated)"}
                else:
                    return IngestResult(
                        ok=False, dry_run=True,
                        error=f"Unknown collection: {collection_name}",
                    )

        coll_id = coll["id"] if coll else None
        coll_name = coll["name"] if coll else None
        coll_slug = coll.get("slug") if coll else None

        # ── Instagram fetch ───────────────────────────────────────────────────────
        try:
            cl = _get_client()
            pk = cl.media_pk_from_url(normalized_url)
            media = cl.media_info(pk)
        except Exception:
            return IngestResult(
                ok=False, dry_run=True,
                error="Instagram rate-limited, try again in a few minutes",
            )

        # ── Build row dicts (no writes) ───────────────────────────────────────────
        media_row = build_media_row(media)
        resource_rows = build_resource_rows(media)

        # ── Auto-classify (read-only LLM via LangGraph agent) ────────────────────
        assignments = []
        llm_reasoning = ""
        if auto_classify:
            agent.set_dry_run(True)
            try:
                event = agent.run_agent({
                    "url": normalized_url,
                    "caption": _media_text(media),
                    "author": getattr(getattr(media, "user", None), "username", None),
                    "media_type": getattr(media, "media_type", None),
                })
            finally:
                agent.set_dry_run(False)

            llm_reasoning = event.reasoning or ""
            primary = {
                "id": event.collection_id,
                "name": event.collection_name,
                "slug": None,
            }
            assigned = [primary] if event.collection_id else []
            if event.created_collection:
                created_coll = True
                assigned.append({
                    "id": event.new_collection_id or "(simulated-new)",
                    "name": event.new_collection_name or "(simulated-new)",
                    "slug": "(simulated)",
                })
            for c in assigned:
                assignments.append({
                    "collection_id": c["id"],
                    "collection_name": c["name"],
                    "source": AUTO_SOURCE,
                })
            if assigned:
                coll_id = str(assigned[0]["id"])
                coll_name = assigned[0]["name"]
                coll_slug = assigned[0].get("slug")
        elif coll_id and coll_id != "(simulated)":
            assignments.append({
                "collection_id": coll_id,
                "collection_name": coll_name,
                "source": source,
            })

        # ── Build payload ────────────────────────────────────────────────────────
        payload = {
            "mode": "dry_run",
            "url": url,
            "normalized_url": normalized_url,
            "source": source,
            "saved_posts_row": media_row,
            "saved_post_resources_rows": resource_rows,
            "assignments": assignments,
            "llm_classification": {
                "categories": [a["collection_name"] for a in assignments],
                "new_collection": (
                    assignments[-1]["collection_name"]
                    if created_coll and assignments and assignments[-1]["collection_id"] == "(simulated-new)"
                    else None
                ),
                "reasoning": llm_reasoning,
            },
            "ingest_job": {
                "url": url,
                "normalized_url": normalized_url,
                "collection_id": coll_id,
                "source": source,
                "status": "pending",
                "telegram_chat_id": telegram_chat_id,
                "telegram_message_id": telegram_message_id,
            },
        }

        print("DRY RUN — no database writes performed.")
        if llm_reasoning:
            chosen = ", ".join(a["collection_name"] for a in assignments) or "(none)"
            print(f"LLM chose: {chosen}")
            print(f"Reason: {llm_reasoning}")
        print(json.dumps(payload, indent=2, default=str))

        return IngestResult(
            ok=True,
            pk=media_row["pk"],
            code=media_row["code"],
            media_type=media_row["media_type"],
            author_username=media_row["author_username"],
            collection_id=str(coll_id) if coll_id else None,
            collection_name=coll_name,
            collection_slug=coll_slug,
            created_collection=created_coll,
            already_existed=False,
            dry_run=True,
            dry_run_data=payload,
            reasoning=llm_reasoning,
        )
    except Exception:
        return IngestResult(ok=False, dry_run=True, error="Unexpected error")
    finally:
        conn.close()


def ingest_instagram_url(
    url: str,
    *,
    collection_id: str | UUID | None = None,
    collection_name: str | None = None,
    create_collection: bool = False,
    source: str,
    telegram_chat_id: int | None = None,
    telegram_message_id: int | None = None,
    dry_run: bool = False,
) -> IngestResult:
    # 1. Parse URL
    normalized_url = parse_instagram_url(url)
    if not normalized_url:
        return IngestResult(ok=False, error="Could not read that Instagram URL")

    if dry_run:
        return _dry_run_ingest(
            url,
            normalized_url,
            collection_id=collection_id,
            collection_name=collection_name,
            create_collection=create_collection,
            source=source,
            telegram_chat_id=telegram_chat_id,
            telegram_message_id=telegram_message_id,
        )

    conn = get_conn()
    job_id = None
    try:
        # 2. Resolve collection
        coll = None
        created_coll = False

        if collection_id:
            coll = get_collection(conn, collection_id)
            if not coll:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO ingest_jobs (url, normalized_url, source, status, error,
                                                 telegram_chat_id, telegram_message_id)
                        VALUES (%s, %s, %s, 'failed', 'Unknown collection', %s, %s)
                        RETURNING id
                        """,
                        (url, normalized_url, source, telegram_chat_id, telegram_message_id),
                    )
                    job_id = str(cur.fetchone()[0])
                conn.commit()
                return IngestResult(ok=False, job_id=job_id, error="Unknown collection")
        elif collection_name:
            coll = get_by_name(conn, collection_name)
            if not coll:
                if create_collection:
                    try:
                        coll = create_collection(conn, collection_name)
                        created_coll = True
                    except ValueError:
                        conn.rollback()
                        return IngestResult(
                            ok=False, error=f"Invalid collection name: {collection_name}"
                        )
                else:
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            INSERT INTO ingest_jobs (url, normalized_url, source, status, error,
                                                     telegram_chat_id, telegram_message_id)
                            VALUES (%s, %s, %s, 'failed', %s, %s, %s)
                            RETURNING id
                            """,
                            (
                                url,
                                normalized_url,
                                source,
                                f"Unknown collection: {collection_name}",
                                telegram_chat_id,
                                telegram_message_id,
                            ),
                        )
                        job_id = str(cur.fetchone()[0])
                    conn.commit()
                    return IngestResult(
                        ok=False, job_id=job_id, error=f"Unknown collection: {collection_name}"
                    )
        # else: no collection specified → defer to auto-classification after fetch
        auto_classify = collection_id is None and collection_name is None

        coll_id = coll["id"] if coll else None
        coll_name = coll["name"] if coll else None
        coll_slug = coll.get("slug") if coll else None

        # 3. Insert ingest_jobs (pending)
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO ingest_jobs (url, normalized_url, collection_id, source, status,
                                         telegram_chat_id, telegram_message_id)
                VALUES (%s, %s, %s, %s, 'pending', %s, %s)
                RETURNING id
                """,
                (url, normalized_url, coll_id, source, telegram_chat_id, telegram_message_id),
            )
            job_id = str(cur.fetchone()[0])
        conn.commit()

        # 4. Instagram fetch
        try:
            cl = _get_client()
            pk = cl.media_pk_from_url(normalized_url)
            media = cl.media_info(pk)
        except Exception:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE ingest_jobs SET status = 'failed', "
                    "error = 'Instagram fetch failed', processed_at = now() WHERE id = %s",
                    (job_id,),
                )
            conn.commit()
            return IngestResult(
                ok=False,
                job_id=job_id,
                error="Instagram rate-limited, try again in a few minutes",
            )

        # 5-7. Upsert media + resources, assign, mark done
        try:
            post_pk, inserted = upsert_media(conn, media)
            upsert_resources(conn, post_pk, media)

            if auto_classify:
                # LangGraph agent decides existing-or-new; the agent's own
                # tools perform lookup + create (idempotent). Ingest is then
                # responsible only for attaching the post (the agent may
                # have done it too, but assign_post is also idempotent).
                event = agent.run_agent({
                    "url": normalized_url,
                    "caption": _media_text(media),
                    "author": getattr(getattr(media, "user", None), "username", None),
                    "media_type": getattr(media, "media_type", None),
                })

                if event.ok and event.collection_id:
                    coll_id = event.collection_id
                    coll_name = event.collection_name
                    coll_slug = None
                    created_coll = event.created_collection
                    # Always do the assignment here so ingest owns the
                    # source='llm_auto' attribution uniformly.
                    assign_post(conn, post_pk, coll_id, AUTO_SOURCE)
                    with conn.cursor() as cur:
                        cur.execute(
                            "UPDATE ingest_jobs SET collection_id = %s WHERE id = %s",
                            (coll_id, job_id),
                        )
                else:
                    # Agent failed or returned no collection — Inbox fallback.
                    inbox = get_by_name(conn, "Inbox")
                    if inbox:
                        coll_id = inbox["id"]
                        coll_name = inbox["name"]
                        coll_slug = inbox.get("slug")
                        assign_post(conn, post_pk, coll_id, AUTO_SOURCE)
                        with conn.cursor() as cur:
                            cur.execute(
                                "UPDATE ingest_jobs SET collection_id = %s WHERE id = %s",
                                (coll_id, job_id),
                            )
            elif coll_id:
                assign_post(conn, post_pk, coll_id, source)

            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE ingest_jobs SET status = 'done', result_pk = %s, "
                    "processed_at = now() WHERE id = %s",
                    (post_pk, job_id),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE ingest_jobs SET status = 'failed', "
                    "error = 'Database error', processed_at = now() WHERE id = %s",
                    (job_id,),
                )
            conn.commit()
            return IngestResult(ok=False, job_id=job_id, error="Database error")

        return IngestResult(
            ok=True,
            job_id=job_id,
            pk=post_pk,
            code=media.code,
            media_type=media.media_type,
            author_username=media.user.username,
            collection_id=coll_id,
            collection_name=coll_name,
            collection_slug=coll_slug,
            created_collection=created_coll,
            already_existed=not inserted,
        )
    except Exception:
        if job_id:
            try:
                conn.rollback()
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE ingest_jobs SET status = 'failed', "
                        "error = 'Unexpected error', processed_at = now() WHERE id = %s",
                        (job_id,),
                    )
                conn.commit()
            except Exception:
                pass
        return IngestResult(ok=False, job_id=job_id, error="Unexpected error")
    finally:
        conn.close()


# ── CLI ───────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Ingest an Instagram URL")
    parser.add_argument("--url", required=True, help="Instagram post/reel URL")
    parser.add_argument("--collection", default=None, help="Collection name (default: Inbox)")
    parser.add_argument("--create", action="store_true", help="Create collection if it doesn't exist")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and classify but write nothing to DB")
    args = parser.parse_args()

    result = ingest_instagram_url(
        args.url,
        collection_name=args.collection,
        create_collection=args.create,
        source="api",
        dry_run=args.dry_run,
    )
    if result.ok:
        if result.dry_run:
            print(f"[DRY RUN] Would save to {result.collection_name}")
            print(f"pk={result.pk} code={result.code}")
        else:
            print(f"Saved to {result.collection_name}")
            print(f"pk={result.pk} code={result.code} already_existed={result.already_existed}")
    else:
        print(f"Error: {result.error}")
        sys.exit(1)
