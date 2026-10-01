"""Canonical ingest pipeline."""
from __future__ import annotations

import json
import re
import sys
from contextlib import contextmanager
from typing import Callable, Iterator
from uuid import UUID

from ingest_hub import agent
from ingest_hub.collections import (
    assign_post,
    create_collection,
    get_by_name,
    get_collection,
)
from ingest_hub.db import get_conn, upsert_media, upsert_resources, build_media_row, build_resource_rows
from ingest_hub.ingest.jobs import (
    insert_pending as _job_insert_pending,
    reset_for_retry as _job_reset_for_retry,
    insert_failed as _job_insert_failed,
    mark as _job_mark,
    set_collection as _job_set_collection,
    list_failed as _list_failed_jobs,
)
from ingest_hub.ingest.models import IngestResult
from ingest_hub.rag import index_saved_post, is_configured as rag_configured
from ingest_hub.instagram_access import InstagramAccessError, fetch_media_from_url
from ingest_hub.media.reel_worker import enqueue_reel_job

AUTO_SOURCE = "llm_auto"


@contextmanager
def _savepoint(conn, name: str) -> Iterator[None]:
    """Run the block inside a savepoint; roll back only the block on error.

    A failed reel enqueue (e.g. missing reel_jobs table) used to abort the
    open ingest transaction, poisoning every statement after it. The savepoint
    confines the rollback to the enqueue so the successful ingest continues.
    """
    conn.execute(f"SAVEPOINT {name}")
    try:
        yield
    except Exception:
        conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
        raise
    else:
        conn.execute(f"RELEASE SAVEPOINT {name}")


_INSTAGRAM_URL_RE = re.compile(
    r"(https?://(?:www\.|m\.)?instagram\.com/(?:reel|reels|p|tv)/[A-Za-z0-9_-]+/?)",
    re.IGNORECASE,
)


ProgressHook = Callable[[str, str], None]

_MEDIA_TYPE_LABELS = {1: "Photo", 2: "Reel", 8: "Carousel"}


def _make_emitter(url: str, source: str, on_progress: ProgressHook | None):
    """Build an emit(stage, detail) that logs each stage and forwards it onward."""
    def emit(stage: str, detail: str = "") -> None:
        suffix = f" detail={detail}" if detail else ""
        print(f"[ingest] {stage} source={source} url={url}{suffix}", flush=True)
        if on_progress is None:
            return
        # A failing progress hook must never abort an in-flight ingest.
        try:
            on_progress(stage, detail)
        except Exception as exc:
            print(f"[ingest] progress hook failed at {stage}: {exc}", flush=True)

    return emit


def _describe_media(media) -> str:
    """Short human label for a fetched media object."""
    label = _MEDIA_TYPE_LABELS.get(getattr(media, "media_type", None), "Post")
    user = getattr(media, "user", None)
    username = getattr(user, "username", None) if user else None
    author = f"@{username}" if username else "unknown author"
    return f"{label} by {author}"


def parse_instagram_url(text: str) -> str | None:
    """Extract the first Instagram post/reel/tv URL from free text."""
    if not text:
        return None
    m = _INSTAGRAM_URL_RE.search(text)
    return m.group(1) if m else None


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
                    create_if_missing: bool, dry_run: bool):
    """Look up (or create) the target collection."""
    if collection_id:
        c = get_collection(conn, collection_id)
        return (c, False) if c else None

    if collection_name:
        c = get_by_name(conn, collection_name)
        if c:
            return (c, False)
        if not create_if_missing:
            return None
        if dry_run:
            return ({"id": "(simulated)", "name": collection_name, "slug": "(simulated)"}, True)
        try:
            return (create_collection(conn, collection_name), True)
        except ValueError:
            return None

    return None


def _fetch_instagram(normalized_url: str):
    """Resolve normalized_url through public GraphQL, then authenticated fallback."""
    return fetch_media_from_url(normalized_url)


def _run_agent(*, url: str, media, dry_run: bool):
    """Run the LangGraph agent for topic classification."""
    post = {
        "url": url,
        "caption": _media_text(media),
        "author": getattr(getattr(media, "user", None), "username", None),
        "media_type": getattr(media, "media_type", None),
    }
    if dry_run:
        agent.tools.set_dry_run(True)
        try:
            return agent.run_agent(post)
        finally:
            agent.tools.set_dry_run(False)
    return agent.run_agent(post)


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
    on_progress: ProgressHook | None = None,
) -> IngestResult:
    """Canonical 7-step ingest flow shared by live + dry-run paths."""
    emit = _make_emitter(url, source, on_progress)
    emit("received", "dry run" if dry_run else "")

    normalized_url = parse_instagram_url(url)
    if not normalized_url:
        emit("failed", "unrecognized URL")
        return IngestResult(ok=False, dry_run=dry_run, error="Could not read that Instagram URL")

    conn = get_conn()
    job_id: str | None = None
    auto_classify = collection_id is None and collection_name is None
    agent_new_collection_name: str | None = None
    try:
        coll = None
        created_coll = False
        if not auto_classify:
            resolved = _resolve_target(
                conn,
                collection_id=collection_id,
                collection_name=collection_name,
                create_if_missing=create_collection,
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
                emit("failed", err)
                return IngestResult(ok=False, dry_run=dry_run, job_id=job_id, error=err)
            coll, created_coll = resolved
            emit(
                "collection_created" if created_coll else "collection_resolved",
                coll["name"],
            )

        coll_id = coll["id"] if coll else None
        coll_name = coll["name"] if coll else None
        coll_slug = coll.get("slug") if coll else None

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
            emit("job_created", str(job_id))

        emit("fetching", normalized_url)
        try:
            media = _fetch_instagram(normalized_url)
        except InstagramAccessError as exc:
            err = str(exc)
            if not dry_run and job_id:
                _job_mark(conn, job_id, status="failed", error=err)
                conn.commit()
            emit("failed", err)
            return IngestResult(ok=False, dry_run=dry_run, job_id=job_id, error=err)
        except Exception as exc:
            err = f"Instagram URL resolution failed ({type(exc).__name__})"
            if not dry_run and job_id:
                _job_mark(conn, job_id, status="failed", error=err)
                conn.commit()
            emit("failed", err)
            return IngestResult(ok=False, dry_run=dry_run, job_id=job_id, error=err)
        emit("fetched", _describe_media(media))

        media_row = build_media_row(media)
        emit("saving", "")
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
            emit("failed", err)
            return IngestResult(ok=False, dry_run=dry_run, job_id=job_id, error=err)
        if dry_run:
            emit("saved", "simulated")
        else:
            emit("saved", "new post" if inserted else "already existed")

        # Queue reel videos for the reel-worker (video -> S3 archival).
        # Non-fatal: a queue failure must never break a successful ingest.
        # The savepoint keeps a failed enqueue from aborting the open
        # ingest transaction; the ingest continues on the rolled-back state.
        if not dry_run and post_pk and media_row.get("media_type") == 2:
            try:
                with _savepoint(conn, "reel_enqueue"):
                    if enqueue_reel_job(conn, post_pk):
                        emit("reel_queued", str(post_pk))
            except Exception as exc:
                print(f"[ingest] reel enqueue failed (non-fatal): {exc}")

        assignments: list[dict] = []
        reasoning = ""
        if auto_classify:
            emit("classifying", "")
            event = _run_agent(url=normalized_url, media=media, dry_run=dry_run)
            reasoning = event.reasoning or ""
            if event.ok and event.collection_id:
                emit(
                    "collection_created" if event.created_collection else "classified",
                    event.collection_name or "",
                )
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
                emit("classify_fallback", reasoning or "no confident match")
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
            assignments.append({
                "collection_id": coll_id,
                "collection_name": coll_name,
                "source": source,
            })
            if not dry_run:
                assign_post(conn, post_pk, coll_id, source)

        emit("filed", coll_name or "(none)")

        if not dry_run:
            _job_mark(conn, job_id, status="done", result_pk=post_pk)
            conn.commit()

        # Embed caption + transcript into the shared post_chunks store so the
        # reel is RAG-retrievable immediately. Runs as a separate non-fatal
        # step after the job is committed; failures leave embedded_at NULL for
        # the index_pending sweep to retry, and never fail the ingest.
        if not dry_run and post_pk and rag_configured():
            emit("embedding", "")
            try:
                index_saved_post(conn, post_pk)
                conn.commit()
                emit("embedded", f"pk={post_pk}")
            except Exception as exc:  # noqa: BLE001
                try:
                    conn.rollback()
                except Exception:  # noqa: BLE001
                    pass
                print(f"[ingest] embed failed pk={post_pk}: {exc}", flush=True)
                emit("embedding_skipped", str(exc))

        emit("done", f"pk={post_pk}" if post_pk else "")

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
        emit("failed", str(e) or "Unexpected error")
        return IngestResult(ok=False, dry_run=dry_run, job_id=job_id,
                            error=str(e) or "Unexpected error")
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
    on_progress: ProgressHook | None = None,
) -> IngestResult:
    """Public entry point."""
    return _ingest_pipeline(
        url,
        dry_run=dry_run,
        source=source,
        collection_id=collection_id,
        collection_name=collection_name,
        create_collection=create_collection,
        telegram_chat_id=telegram_chat_id,
        telegram_message_id=telegram_message_id,
        on_progress=on_progress,
    )


def retry_failed_ingest_jobs(*, limit: int = 25) -> dict:
    """Retry failed rows in ingest_jobs using the current Instagram session."""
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
