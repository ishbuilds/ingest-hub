"""ingest.py — resolve an Instagram URL and upsert into the database.

Reusable by capture.py (Telegram + HTTP) and as a standalone CLI.

Both the dry-run and the live paths go through `_ingest_pipeline`. The
only differences are: (1) whether INSERTs/UPDATEs hit the database, and
(2) whether `agent.tools.DRY_RUN` is toggled around the auto-classify
call so the agent's create/assign tools return simulated responses.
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
    assign_post,
    create_collection,
    get_by_name,
    get_collection,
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
    and ignores trailing query params. Returns None if no match.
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


# ── Helpers ───────────────────────────────────────────────────────────────────


def _media_text(media) -> str:
    """Compact text blob for LLM classification: caption + author tag."""
    parts: list[str] = []
    if getattr(media, "caption_text", None):
        parts.append(media.caption_text)
    user = getattr(media, "user", None)
    username = getattr(user, "username", None) if user else None
    if username:
        parts.append(f"[author: @{username}]")
    return "\n".join(parts).strip()


def _resolve_target(conn, *, collection_id, collection_name,
                    create_collection: bool, dry_run: bool):
    """Look up (or create) the target collection.

    Returns `(coll_dict, created)` on success, or `None` when:
      - `collection_id` was given but missing,
      - `collection_name` was given but missing and `create_collection=False`,
      - `create_collection=True` and the name was invalid (`ValueError`).

    In dry-run mode, `create_collection=True` with a missing name returns a
    simulated dict (`id="(simulated)"`) and `created=True` without writing.
    """
    if collection_id:
        c = get_collection(conn, collection_id)
        return (c, False) if c else None

    if collection_name:
        c = get_by_name(conn, collection_name)
        if c:
            return (c, False)
        if not create_collection:
            return None
        if dry_run:
            return ({"id": "(simulated)", "name": collection_name, "slug": "(simulated)"}, True)
        try:
            return (create_collection(conn, collection_name), True)
        except ValueError:
            return None

    return None  # auto-classify mode


def _fetch_instagram(normalized_url: str):
    """Resolve normalized_url on Instagram; raises on rate-limit / 404."""
    cl = _get_client()
    pk = cl.media_pk_from_url(normalized_url)
    return cl.media_info(pk)


def _run_agent(*, url: str, media, dry_run: bool):
    """Run the LangGraph agent for topic classification.

    `dry_run=True` toggles `agent.tools.DRY_RUN` so the agent's own
    create/assign tools return simulated responses instead of writing.
    """
    post = {
        "url": url,
        "caption": _media_text(media),
        "author": getattr(getattr(media, "user", None), "username", None),
        "media_type": getattr(media, "media_type", None),
    }
    if dry_run:
        agent.set_dry_run(True)
        try:
            return agent.run_agent(post)
        finally:
            agent.set_dry_run(False)
    return agent.run_agent(post)


# ── ingest_jobs row management (live path only) ───────────────────────────────


def _job_insert_pending(conn, *, url, normalized_url, collection_id, source,
                        telegram_chat_id, telegram_message_id):
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO ingest_jobs (url, normalized_url, collection_id, source, status,
                                     telegram_chat_id, telegram_message_id)
            VALUES (%s, %s, %s, %s, 'pending', %s, %s)
            RETURNING id
            """,
            (url, normalized_url, collection_id, source, telegram_chat_id, telegram_message_id),
        )
        return str(cur.fetchone()[0])


def _job_reset_for_retry(conn, job_id):
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE ingest_jobs
            SET status='pending', error=NULL, result_pk=NULL, processed_at=NULL
            WHERE id=%s
            """,
            (job_id,),
        )


def _job_insert_failed(conn, *, url, normalized_url, source, error,
                       telegram_chat_id, telegram_message_id):
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO ingest_jobs (url, normalized_url, source, status, error,
                                     telegram_chat_id, telegram_message_id)
            VALUES (%s, %s, %s, 'failed', %s, %s, %s)
            RETURNING id
            """,
            (url, normalized_url, source, error, telegram_chat_id, telegram_message_id),
        )
        return str(cur.fetchone()[0])


def _job_mark(conn, job_id, *, status, result_pk=None, error=None):
    with conn.cursor() as cur:
        if status == "done":
            cur.execute(
                "UPDATE ingest_jobs SET status='done', result_pk=%s, processed_at=now() "
                "WHERE id=%s",
                (result_pk, job_id),
            )
        else:
            cur.execute(
                "UPDATE ingest_jobs SET status='failed', error=%s, processed_at=now() "
                "WHERE id=%s",
                (error, job_id),
            )


def _job_set_collection(conn, job_id, collection_id):
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE ingest_jobs SET collection_id=%s WHERE id=%s",
            (collection_id, job_id),
        )


def _list_failed_jobs(conn, limit: int) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, url, normalized_url, collection_id, source,
                   telegram_chat_id, telegram_message_id
            FROM ingest_jobs
            WHERE status='failed'
            ORDER BY created_at ASC
            LIMIT %s
            """,
            (limit,),
        )
        rows = cur.fetchall()

    jobs = []
    for row in rows:
        jobs.append(
            {
                "id": str(row[0]),
                "url": row[1],
                "normalized_url": row[2],
                "collection_id": str(row[3]) if row[3] else None,
                "source": row[4],
                "telegram_chat_id": row[5],
                "telegram_message_id": row[6],
            }
        )
    return jobs


# ── Pipeline ──────────────────────────────────────────────────────────────────


def _ingest_pipeline(
    url: str,
    *,
    dry_run: bool,
    source: str,
    collection_id=None,
    collection_name=None,
    create_collection: bool = False,
    telegram_chat_id=None,
    telegram_message_id=None,
    retry_job_id: str | None = None,
) -> IngestResult:
    """Canonical 7-step ingest flow shared by live + dry-run paths.

    1. parse URL
    2. resolve target collection (id > name > auto-classify)
    3. insert ingest_jobs pending (live only)
    4. fetch from Instagram
    5. upsert saved_posts + saved_post_resources
    6. assign_post (and optionally auto-classify via agent)
    7. mark ingest_jobs done (live only)

    With `dry_run=True`, steps 3, 5, 6 (writes), and 7 record what *would*
    happen and emit it via `dry_run_data`; nothing is persisted.
    """
    normalized_url = parse_instagram_url(url)
    if not normalized_url:
        return IngestResult(ok=False, dry_run=dry_run, error="Could not read that Instagram URL")

    conn = get_conn()
    job_id: str | None = None
    auto_classify = collection_id is None and collection_name is None
    # Captured when auto-classify fires; consumed by the dry-run payload pass.
    agent_new_collection_name: str | None = None
    try:
        # 2. Resolve target collection (skip when auto-classify — assignment
        #    happens later based on the agent's pick).
        coll = None
        created_coll = False
        if not auto_classify:
            resolved = _resolve_target(
                conn,
                collection_id=collection_id,
                collection_name=collection_name,
                create_collection=create_collection,
                dry_run=dry_run,
            )
            if resolved is None:
                if create_collection and collection_name:
                    err = f"Invalid collection name: {collection_name}"
                elif collection_name:
                    err = f"Unknown collection: {collection_name}"
                else:
                    err = "Unknown collection"
                if not dry_run:
                    if retry_job_id:
                        job_id = retry_job_id
                        _job_mark(conn, job_id, status="failed", error=err)
                    else:
                        job_id = _job_insert_failed(
                            conn, url=url, normalized_url=normalized_url, source=source,
                            error=err, telegram_chat_id=telegram_chat_id,
                            telegram_message_id=telegram_message_id,
                        )
                    conn.commit()
                return IngestResult(ok=False, dry_run=dry_run, job_id=job_id, error=err)
            coll, created_coll = resolved

        coll_id = coll["id"] if coll else None
        coll_name = coll["name"] if coll else None
        coll_slug = coll.get("slug") if coll else None

        # 3. Insert ingest_jobs pending (live only).
        if not dry_run:
            if retry_job_id:
                _job_reset_for_retry(conn, retry_job_id)
                job_id = retry_job_id
            else:
                job_id = _job_insert_pending(
                    conn, url=url, normalized_url=normalized_url,
                    collection_id=coll_id, source=source,
                    telegram_chat_id=telegram_chat_id,
                    telegram_message_id=telegram_message_id,
                )
            conn.commit()

        # 4. Fetch from Instagram.
        try:
            media = _fetch_instagram(normalized_url)
        except Exception:
            err = "Instagram rate-limited, try again in a few minutes"
            if not dry_run and job_id:
                _job_mark(conn, job_id, status="failed", error="Instagram fetch failed")
                conn.commit()
            return IngestResult(ok=False, dry_run=dry_run, job_id=job_id, error=err)

        # 5. Build row dicts and upsert (live only writes).
        media_row = build_media_row(media)
        try:
            if dry_run:
                post_pk, inserted = None, False
            else:
                post_pk, inserted = upsert_media(conn, media)
                upsert_resources(conn, post_pk, media)
        except Exception:
            err = "Database error"
            if not dry_run and job_id:
                _job_mark(conn, job_id, status="failed", error=err)
                conn.commit()
            return IngestResult(ok=False, dry_run=dry_run, job_id=job_id, error=err)

        # 6. Assign / auto-classify.
        assignments: list[dict] = []
        reasoning = ""
        if auto_classify:
            event = _run_agent(url=normalized_url, media=media, dry_run=dry_run)
            reasoning = event.reasoning or ""
            if event.ok and event.collection_id:
                coll_id = event.collection_id
                coll_name = event.collection_name
                coll_slug = None
                created_coll = event.created_collection
                if event.created_collection and event.new_collection_name:
                    agent_new_collection_name = event.new_collection_name
                assignments.append({
                    "collection_id": coll_id,
                    "collection_name": coll_name,
                    "source": AUTO_SOURCE,
                })
                if not dry_run:
                    assign_post(conn, post_pk, coll_id, AUTO_SOURCE)
                    _job_set_collection(conn, job_id, coll_id)
            else:
                # Agent unavailable / no pick → Inbox fallback.
                inbox = get_by_name(conn, "Inbox")
                if inbox:
                    coll_id = inbox["id"]
                    coll_name = inbox["name"]
                    coll_slug = inbox.get("slug")
                    assignments.append({
                        "collection_id": coll_id,
                        "collection_name": coll_name,
                        "source": AUTO_SOURCE,
                    })
                    if not dry_run:
                        assign_post(conn, post_pk, coll_id, AUTO_SOURCE)
                        _job_set_collection(conn, job_id, coll_id)
        elif coll_id and coll_id != "(simulated)":
            # Skip the assignment row when dry-run had to simulate a
            # user-supplied `create_collection=True` path; otherwise identical.
            assignments.append({
                "collection_id": coll_id,
                "collection_name": coll_name,
                "source": source,
            })
            if not dry_run:
                assign_post(conn, post_pk, coll_id, source)

        # 7. Mark ingest_jobs done (live only).
        if not dry_run:
            _job_mark(conn, job_id, status="done", result_pk=post_pk)
            conn.commit()

        if dry_run:
            payload = {
                "mode": "dry_run",
                "url": url,
                "normalized_url": normalized_url,
                "source": source,
                "saved_posts_row": media_row,
                "saved_post_resources_rows": build_resource_rows(media),
                "assignments": assignments,
                "llm_classification": {
                    "categories": [a["collection_name"] for a in assignments],
                    "new_collection": agent_new_collection_name,
                    "reasoning": reasoning,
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
            chosen = ", ".join(a["collection_name"] for a in assignments) or "(none)"
            print("DRY RUN — no database writes performed.")
            if reasoning:
                print(f"LLM chose: {chosen}")
                print(f"Reason: {reasoning}")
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
                reasoning=reasoning,
            )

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
    except Exception as e:
        if not dry_run and job_id:
            try:
                conn.rollback()
                _job_mark(conn, job_id, status="failed", error=str(e) or "Unexpected error")
                conn.commit()
            except Exception:
                pass
        return IngestResult(ok=False, dry_run=dry_run, job_id=job_id,
                            error=str(e) or "Unexpected error")
    finally:
        conn.close()


# ── Public entry point ────────────────────────────────────────────────────────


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
    """Public entry point. Same signature as before; internals use the unified pipeline."""
    return _ingest_pipeline(
        url,
        dry_run=dry_run,
        source=source,
        collection_id=collection_id,
        collection_name=collection_name,
        create_collection=create_collection,
        telegram_chat_id=telegram_chat_id,
        telegram_message_id=telegram_message_id,
    )


def retry_failed_ingest_jobs(*, limit: int = 25) -> dict:
    """Retry failed rows in ingest_jobs using the current IG session.

    This reuses existing ingest_jobs rows instead of creating new job rows.
    Intended for replay after switching to an account with access.
    """
    if limit <= 0:
        raise ValueError("limit must be > 0")

    conn = get_conn()
    try:
        jobs = _list_failed_jobs(conn, limit)
    finally:
        conn.close()

    retried = 0
    succeeded = 0
    failed = 0
    details = []

    for job in jobs:
        retried += 1
        result = _ingest_pipeline(
            job["normalized_url"] or job["url"],
            dry_run=False,
            source=job["source"] or "api",
            collection_id=job["collection_id"],
            telegram_chat_id=job["telegram_chat_id"],
            telegram_message_id=job["telegram_message_id"],
            retry_job_id=job["id"],
        )
        ok = bool(result.ok)
        if ok:
            succeeded += 1
        else:
            failed += 1
        details.append(
            {
                "job_id": job["id"],
                "ok": ok,
                "pk": result.pk,
                "collection_name": result.collection_name,
                "error": result.error,
            }
        )

    return {
        "retried": retried,
        "succeeded": succeeded,
        "failed": failed,
        "details": details,
    }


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
