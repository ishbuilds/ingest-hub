"""Ingestion of X (twitter/x.com) and Threads posts via the vendored xthread2md.

Mirrors the Instagram ingest flow: fetch → upsert (idempotent on the
stable post id) → enqueue for embedding, with progress reporting and
explicit handling of the module's error types. One row is stored per
post in a thread (root-first), linked back to the thread root.

Entry points:
    ingest_social_url(url)   — dispatches on the URL host
    ingest_x_thread(url)     — thin wrapper for X posts
    ingest_threads_post(url) — thin wrapper for Threads posts
"""
from __future__ import annotations

import re
import threading
import time
from typing import Callable

from psycopg.types.json import Jsonb

from xthread2md import fetch_thread, thread_to_markdown
from xthread2md.errors import FetchError, InvalidUrlError, TweetNotFoundError
from xthread2md.threads_urls import is_threads_url
from xthread2md.urls import parse_status_url

from ingest_hub.db import get_conn
from ingest_hub.ingest.jobs import insert_pending, mark
from ingest_hub.ingest.models import IngestResult
from ingest_hub.rag import index_social_post, is_configured as rag_configured

# x.com / twitter.com (and FixTweet mirrors) — /<user>/status/<id> or /i/status/<id>
_X_URL_RE = re.compile(
    r"https?://(?:www\.|m\.|mobile\.)?(?:x\.com|twitter\.com|fxtwitter\.com|vxtwitter\.com|fixupx\.com)/[^/\s]+/status(?:es)?/\d+",
    re.IGNORECASE,
)
# threads.com / threads.net — /@user/post/<id>, /t/<id>, /share/<id>
_THREADS_URL_RE = re.compile(
    r"https?://(?:www\.)?(?:threads\.com|threads\.net)/(?:@[^/]+/post/[A-Za-z0-9_-]+|t/[A-Za-z0-9_-]+|share/[A-Za-z0-9_-]+)",
    re.IGNORECASE,
)

ProgressHook = Callable[[str, str], None]

# Polite, unauthenticated fetching: keep ~1.5s between provider hits.
_MIN_FETCH_GAP = 1.5
_last_fetch_ts = 0.0
_pace_lock = threading.Lock()


def _pace() -> None:
    """Ensure at least _MIN_FETCH_GAP seconds between provider requests.

    Thread-safe: the lock prevents concurrent callers from reading a stale
    timestamp and firing simultaneously.
    """
    global _last_fetch_ts
    with _pace_lock:
        now = time.monotonic()
        wait = _MIN_FETCH_GAP - (now - _last_fetch_ts)
        if wait > 0:
            time.sleep(wait)
        _last_fetch_ts = time.monotonic()


def platform_of(url: str) -> str | None:
    """'x' | 'threads' | None for a recognizable post URL."""
    if not url:
        return None
    if is_threads_url(url):
        return "threads"
    try:
        parse_status_url(url)
        return "x"
    except InvalidUrlError:
        return None


def parse_social_url(text: str) -> tuple[str, str] | None:
    """Extract the first X or Threads post URL from free text.

    Returns (url, platform) or None. X links are tried first so an
    fxtwitter mirror isn't misread as Threads.
    """
    if not text:
        return None
    m = _X_URL_RE.search(text)
    if m:
        return m.group(0), "x"
    m = _THREADS_URL_RE.search(text)
    if m:
        return m.group(0), "threads"
    return None


def _platform_label(platform: str) -> str:
    return "X" if platform == "x" else "Threads"


def _make_emitter(url: str, source: str, on_progress: ProgressHook | None):
    def emit(stage: str, detail: str = "") -> None:
        suffix = f" detail={detail}" if detail else ""
        print(f"[ingest-social] {stage} source={source} url={url}{suffix}", flush=True)
        if on_progress is None:
            return
        try:
            on_progress(stage, detail)
        except Exception as exc:  # noqa: BLE001
            print(f"[ingest-social] progress hook failed at {stage}: {exc}", flush=True)

    return emit


def _preserve_storage_keys(conn, platform: str, post_id: str, media_items: list) -> None:
    """Carry S3 ``storage_key`` values across re-ingests (IG-saves parity).

    The fresh provider payload never contains ``storage_key``; without this
    a re-ingest would wipe the keys the media worker wrote and force the
    next worker run to redo S3 existence checks for every image. IG saves
    never has this problem because its resource upsert only touches URL
    columns, never the S3 key columns. Matches items by URL.
    """
    if not media_items:
        return
    with conn.cursor() as cur:
        cur.execute(
            "SELECT media FROM social_posts WHERE platform = %s AND post_id = %s",
            (platform, post_id),
        )
        row = cur.fetchone()
    if not row or not isinstance(row[0], list):
        return
    key_by_url = {
        item["url"]: item["storage_key"]
        for item in row[0]
        if isinstance(item, dict) and item.get("url") and item.get("storage_key")
    }
    if not key_by_url:
        return
    for item in media_items:
        if isinstance(item, dict) and not item.get("storage_key"):
            sk = key_by_url.get(item.get("url"))
            if sk:
                item["storage_key"] = sk


def _upsert_social_post(conn, tweet_dict: dict, *, platform, thread_root_id, position, source_url, markdown_doc) -> bool:
    """Insert/update one social_posts row. Returns True if newly inserted.

    The ON CONFLICT clause preserves ``embedded_at`` when the embeddable
    content (``text`` or ``markdown_doc``) is unchanged, so engagement-only
    or media-storage-key updates do not force a costly re-embedding pass.
    When the indexed content does change, ``embedded_at`` is cleared to NULL
    so ``reindex.py --pending-only`` picks it up.
    """
    author = tweet_dict.get("author") or {}

    # Never lose S3 keys the media worker already wrote on a re-ingest.
    media_items = tweet_dict.get("media") or []
    _preserve_storage_keys(conn, platform, tweet_dict["id"], media_items)

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO social_posts (
                platform, post_id, post_url, thread_root_id, position_in_thread,
                author_name, author_handle, author_profile_url, author_verified, author_avatar_url,
                created_at, text, lang,
                likes, reposts, replies, views,
                media, quote, source_url, markdown_doc, raw_json
            ) VALUES (
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s, %s, %s
            )
            ON CONFLICT (platform, post_id) DO UPDATE SET
                post_url           = EXCLUDED.post_url,
                thread_root_id     = EXCLUDED.thread_root_id,
                position_in_thread = EXCLUDED.position_in_thread,
                author_name        = EXCLUDED.author_name,
                author_handle      = EXCLUDED.author_handle,
                author_profile_url = EXCLUDED.author_profile_url,
                author_verified    = EXCLUDED.author_verified,
                author_avatar_url  = EXCLUDED.author_avatar_url,
                created_at         = EXCLUDED.created_at,
                text               = EXCLUDED.text,
                lang               = EXCLUDED.lang,
                likes              = EXCLUDED.likes,
                reposts            = EXCLUDED.reposts,
                replies            = EXCLUDED.replies,
                views              = EXCLUDED.views,
                media              = EXCLUDED.media,
                quote              = EXCLUDED.quote,
                source_url         = EXCLUDED.source_url,
                markdown_doc       = EXCLUDED.markdown_doc,
                raw_json           = EXCLUDED.raw_json,
                embedded_at        = CASE
                    WHEN social_posts.text IS DISTINCT FROM EXCLUDED.text
                      OR social_posts.markdown_doc IS DISTINCT FROM EXCLUDED.markdown_doc
                    THEN NULL
                    ELSE social_posts.embedded_at
                END
            RETURNING (xmax = 0) AS inserted
            """,
            (
                platform,
                tweet_dict["id"],
                tweet_dict.get("url") or "",
                thread_root_id,
                position,
                author.get("name"),
                author.get("screen_name") or "unknown",
                author.get("profile_url"),
                bool(author.get("verified")),
                author.get("avatar_url"),
                tweet_dict.get("created_at"),
                tweet_dict.get("text"),
                tweet_dict.get("lang"),
                int(tweet_dict.get("likes") or 0),
                int(tweet_dict.get("reposts") or 0),
                int(tweet_dict.get("replies") or 0),
                int(tweet_dict.get("views") or 0),
                Jsonb(tweet_dict.get("media") or []),
                Jsonb(tweet_dict["quote"]) if tweet_dict.get("quote") is not None else None,
                source_url,
                markdown_doc,
                Jsonb(tweet_dict),
            ),
        )
        return bool(cur.fetchone()[0])


def _ingest_social(
    url: str,
    *,
    platform: str | None,
    dry_run: bool,
    source: str,
    telegram_chat_id=None,
    telegram_message_id=None,
    on_progress: ProgressHook | None = None,
) -> IngestResult:
    emit = _make_emitter(url, source, on_progress)
    emit("received", "dry run" if dry_run else "")

    if platform is None:
        platform = platform_of(url)
    if platform is None:
        emit("failed", "unrecognized URL")
        return IngestResult(ok=False, dry_run=dry_run, error="Could not read that X or Threads URL")

    conn = get_conn()
    job_id: str | None = None
    try:
        if not dry_run:
            job_id = insert_pending(
                conn,
                url=url,
                normalized_url=url,
                collection_id=None,
                source=source,
                telegram_chat_id=telegram_chat_id,
                telegram_message_id=telegram_message_id,
            )
            conn.commit()
            emit("job_created", str(job_id))

        # Fetch (with explicit exception handling + provider-unreachable retry).
        emit("fetching", _platform_label(platform))
        thread = None
        try:
            _pace()
            thread = fetch_thread(url)
        except InvalidUrlError as exc:
            err = f"Invalid URL: {exc}"
            if not dry_run and job_id:
                mark(conn, job_id, status="failed", error=err); conn.commit()
            emit("failed", err)
            return IngestResult(ok=False, dry_run=dry_run, job_id=job_id, error=err)
        except TweetNotFoundError as exc:
            # Deleted / private / bad id — skip permanently, do not retry.
            err = f"Post not found (deleted or private), skipped: {exc}"
            if not dry_run and job_id:
                mark(conn, job_id, status="failed", error=err); conn.commit()
            emit("skip_not_found", err)
            return IngestResult(ok=False, dry_run=dry_run, job_id=job_id, error=err)
        except FetchError as exc:
            # Provider unreachable — retry once after a short backoff, then queue.
            emit("fetch_retry", str(exc))
            try:
                time.sleep(3)
                _pace()
                thread = fetch_thread(url)
            except FetchError as exc2:
                err = f"Provider unavailable; failure recorded for operator retry: {exc2}"
                if not dry_run and job_id:
                    mark(conn, job_id, status="failed", error=err); conn.commit()
                emit("failed", err)
                return IngestResult(ok=False, dry_run=dry_run, job_id=job_id, error=err)
            except InvalidUrlError as exc2:
                err = f"Invalid URL: {exc2}"
                if not dry_run and job_id:
                    mark(conn, job_id, status="failed", error=err); conn.commit()
                return IngestResult(ok=False, dry_run=dry_run, job_id=job_id, error=err)
            except TweetNotFoundError as exc2:
                err = f"Post not found (deleted or private), skipped: {exc2}"
                if not dry_run and job_id:
                    mark(conn, job_id, status="failed", error=err); conn.commit()
                return IngestResult(ok=False, dry_run=dry_run, job_id=job_id, error=err)

        emit("fetched", f"{len(thread)} posts")

        # Render the full thread document once (no second fetch).
        markdown_doc = thread_to_markdown(thread)
        root_id = thread.tweets[0].id

        emit("saving", "")
        inserted_any = False
        rows: list[tuple[str, str]] = []  # (platform, post_id)
        if dry_run:
            for i, tweet in enumerate(thread.tweets):
                rows.append((platform, tweet.id))
            emit("saved", "simulated")
        else:
            for i, tweet in enumerate(thread.tweets):
                td = tweet.to_dict()
                was_inserted = _upsert_social_post(
                    conn,
                    td,
                    platform=platform,
                    thread_root_id=root_id,
                    position=i,
                    source_url=url,
                    markdown_doc=markdown_doc,
                )
                inserted_any = inserted_any or was_inserted
                rows.append((platform, tweet.id))
            conn.commit()
            emit("saved", f"{len(rows)} posts")

        # Enqueue for embedding: inline when configured, else left pending
        # (embedded_at NULL) for the index_pending sweep.
        if not dry_run:
            embedded = 0
            if rag_configured():
                emit("embedding", "")
                for plat, pid in rows:
                    try:
                        index_social_post(conn, plat, pid)
                        embedded += 1
                    except Exception as exc:  # noqa: BLE001
                        print(f"[ingest-social] embed failed {plat}:{pid}: {exc}", flush=True)
                conn.commit()
                emit("embedded", f"{embedded}/{len(rows)}")
            else:
                emit("embedding_skipped", "embeddings not configured; pending sweep will index")

            # Record the root on the job row.
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE ingest_jobs SET result_platform=%s, result_post_id=%s WHERE id=%s",
                    (platform, root_id, job_id),
                )
            mark(conn, job_id, status="done"); conn.commit()

        emit("done", f"root={root_id}")

        root_tweet = thread.tweets[0]
        return IngestResult(
            ok=True,
            job_id=job_id,
            pk=None,
            code=root_id,
            media_type=None,
            author_username=root_tweet.author.screen_name,
            collection_name=f"{_platform_label(platform)} Posts",
            already_existed=not inserted_any if not dry_run else False,
            dry_run=dry_run,
            platform=platform,
            post_count=len(rows),
            post_url=root_tweet.url or url,
        )
    except Exception as e:  # noqa: BLE001
        if not dry_run and job_id:
            try:
                conn.rollback()
                mark(conn, job_id, status="failed", error=str(e) or "Unexpected error")
                conn.commit()
            except Exception:  # noqa: BLE001
                pass
        emit("failed", str(e) or "Unexpected error")
        return IngestResult(ok=False, dry_run=dry_run, job_id=job_id, error=str(e) or "Unexpected error")
    finally:
        conn.close()


def ingest_social_url(
    url: str,
    *,
    source: str,
    telegram_chat_id=None,
    telegram_message_id=None,
    dry_run: bool = False,
    on_progress: ProgressHook | None = None,
) -> IngestResult:
    """Public entry point — dispatches X vs Threads by URL host."""
    return _ingest_social(
        url,
        platform=platform_of(url),
        dry_run=dry_run,
        source=source,
        telegram_chat_id=telegram_chat_id,
        telegram_message_id=telegram_message_id,
        on_progress=on_progress,
    )


def ingest_x_thread(url: str, **kwargs) -> IngestResult:
    """Ingest an X (twitter/x.com) post or thread."""
    return _ingest_social(url, platform="x", **kwargs)


def ingest_threads_post(url: str, **kwargs) -> IngestResult:
    """Ingest a Threads post or thread."""
    return _ingest_social(url, platform="threads", **kwargs)
