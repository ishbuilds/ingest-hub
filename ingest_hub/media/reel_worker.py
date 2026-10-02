"""Reel video worker: archive Instagram reel videos to S3 via a durable queue.

Enqueuers (Telegram ingest, backfill_reels.py) insert 'pending' rows into
reel_jobs. This worker claims them with SELECT ... FOR UPDATE SKIP LOCKED,
downloads the reel video (refreshing expired CDN URLs through the
authenticated Instagram session when needed), uploads the MP4 to S3, and
marks the job done. Transcription (phase 2) will extend process_reel_job.

Run: python -m ingest_hub.media.reel_worker
"""
from __future__ import annotations

import concurrent.futures
import os
import signal
import threading
from datetime import datetime, timezone

from ingest_hub.db import get_conn
from ingest_hub.media.download import (
    _ALLOWED_VIDEO_EXTS,
    _DEFAULT_UA,
    VideoTooLargeError,
    download_video_public_first,
    extract_ig_cdn_expiry,
    guess_video_ext,
)
from ingest_hub.media.storage import (
    delete_object,
    ensure_bucket,
    get_minio_client,
    object_exists,
    upload_bytes,
)
from ingest_hub.media.worker import _refresh_post_from_ig

# Reels are short-form; anything bigger is skipped rather than archived.
MAX_VIDEO_BYTES = int(os.environ.get("REEL_MAX_VIDEO_BYTES", str(300 * 1024 * 1024)))
MAX_ATTEMPTS = int(os.environ.get("REEL_MAX_ATTEMPTS", "5"))
THREADS = int(os.environ.get("REEL_WORKER_THREADS", "4"))
POLL_SECONDS = float(os.environ.get("REEL_WORKER_POLL_SECONDS", "30"))
TIMEOUT_SECONDS = float(os.environ.get("MEDIA_TIMEOUT_SECONDS", "20"))

# Keys written by the thumbnail worker for videos it deliberately skipped.
PLACEHOLDER_SUFFIX = ".placeholder.json"

_shutdown = threading.Event()


def enqueue_reel_job(conn, saved_post_pk: int) -> bool:
    """Insert a pending reel job. No-op while one is pending/processing."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO reel_jobs (saved_post_pk, status)
            VALUES (%s, 'pending')
            ON CONFLICT (saved_post_pk)
            WHERE status IN ('pending', 'processing')
            DO NOTHING
            """,
            (saved_post_pk,),
        )
        return cur.rowcount == 1


def _recover_stale_processing(conn) -> int:
    """Reset 'processing' jobs orphaned by a crashed worker back to 'pending'.

    Runs once at worker startup. A container killed mid-download (SIGKILL
    after the stop grace period, OOM, host reboot) never gets to mark its
    job, and the claim loop only selects 'pending' rows — without this,
    those jobs would sit in 'processing' forever.

    Safe to re-run: ``process_reel_job`` is idempotent (it skips posts that
    already have a real archived video and reuses existing storage objects),
    so a job recovered while its old worker is somehow still alive just gets
    processed twice with the same result.

    Assumes a single reel-worker process (the NAS compose setup).
    """
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE reel_jobs SET status = 'pending', updated_at = now() "
            "WHERE status = 'processing'"
        )
        recovered = cur.rowcount
    conn.commit()
    return recovered


def _claim_job(conn) -> dict | None:
    """Atomically claim one pending job. Returns None when the queue is empty."""
    # SKIP LOCKED lets parallel workers skip rows locked by a sibling
    # instead of blocking on them.
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, saved_post_pk, attempts
              FROM reel_jobs
             WHERE status = 'pending'
             ORDER BY created_at
             FOR UPDATE SKIP LOCKED
             LIMIT 1
            """
        )
        row = cur.fetchone()
        if not row:
            return None
        job_id, post_pk, attempts = row
        cur.execute(
            "UPDATE reel_jobs SET status = 'processing', attempts = attempts + 1,"
            " updated_at = now() WHERE id = %s",
            (job_id,),
        )
    conn.commit()
    return {"id": job_id, "saved_post_pk": post_pk, "attempts": attempts + 1}


def _mark_job(conn, job_id: int, status: str, error: str | None = None) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE reel_jobs SET status = %s, last_error = %s, updated_at = now()"
            " WHERE id = %s",
            (status, error, job_id),
        )
    conn.commit()


def _is_placeholder_key(key: str | None) -> bool:
    return bool(key) and key.endswith(PLACEHOLDER_SUFFIX)


def _download_with_refresh(post_pk: int, code: str, video_url: str) -> tuple[bytes, str]:
    """Download a reel video, refreshing an expired CDN URL once via instagrapi."""
    ua = os.environ.get("MEDIA_USER_AGENT", _DEFAULT_UA)
    expiry = extract_ig_cdn_expiry(video_url)
    if expiry is not None and expiry <= datetime.now(timezone.utc):
        # The signed CDN URL is already expired: the public attempt and its
        # cookie retry would both 403 for certain, so skip straight to the
        # refresh instead of burning requests (and cookie uses) on it.
        print(
            f"  [reel {post_pk}] stored video URL expired"
            f" {expiry:%Y-%m-%d}; refreshing from Instagram..."
        )
    else:
        try:
            return download_video_public_first(
                video_url, TIMEOUT_SECONDS, ua, max_bytes=MAX_VIDEO_BYTES
            )
        except PermissionError:
            print(f"  [reel {post_pk}] 403 on video — refreshing from Instagram...")
    refreshed = _refresh_post_from_ig(post_pk, code)
    fresh_url = (refreshed or {}).get("video_url") or ""
    if not fresh_url or fresh_url == video_url:
        raise PermissionError("video URL refresh did not yield a new URL")
    print(f"  [reel {post_pk}] refresh succeeded, retrying download...")
    return download_video_public_first(
        fresh_url, TIMEOUT_SECONDS, ua, max_bytes=MAX_VIDEO_BYTES
    )


def _finalize_reel_archive(conn, minio_client, bucket, pk, key, video_key) -> None:
    """Record the archived video key and clean up the thumbnail placeholder.

    The DB update is a single commit, so a kill either lands it fully or not
    at all — there is no half-written state.
    """
    # Clean up the JSON placeholder the thumbnail worker left behind.
    if _is_placeholder_key(video_key):
        try:
            delete_object(minio_client, bucket, video_key)
        except Exception as exc:
            print(f"  [reel {pk}] placeholder cleanup failed (non-fatal): {exc}")

    with conn.cursor() as cur:
        cur.execute(
            "UPDATE saved_posts SET storage_video_key = %s, storage_bucket = %s,"
            " downloaded_at = now() WHERE pk = %s",
            (key, bucket, pk),
        )
    conn.commit()


def process_reel_job(conn, job: dict) -> str:
    """Process one claimed job. Returns 'done' or 'skipped'.

    Raises on failure; the caller marks the job failed/pending-retry.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT pk, code, media_type, video_url, storage_video_key"
            " FROM saved_posts WHERE pk = %s",
            (job["saved_post_pk"],),
        )
        row = cur.fetchone()
    if not row:
        return "skipped"  # post deleted after enqueue
    pk, code, media_type, video_url, video_key = row
    if media_type != 2:
        return "skipped"  # not a reel; nothing to archive
    if video_key and not _is_placeholder_key(video_key):
        return "done"  # real video already archived (idempotent re-run)
    if not video_url:
        raise ValueError("no video_url stored for reel")

    minio_client = get_minio_client()
    bucket = os.environ.get("MINIO_BUCKET", "ig-saves")
    ensure_bucket(minio_client, bucket)

    # Fast path: a previous run may have uploaded the video but been killed
    # before the DB update. The key is deterministic per post, so probe all
    # playable extensions and reuse the object without re-downloading.
    for ext in sorted(_ALLOWED_VIDEO_EXTS):
        key = f"posts/{pk}/video{ext}"
        if object_exists(minio_client, bucket, key):
            print(f"  [reel {pk}] {key} already in storage, reusing (skipped download)")
            _finalize_reel_archive(conn, minio_client, bucket, pk, key, video_key)
            return "done"

    data, content_type = _download_with_refresh(pk, code or "", video_url)
    ext = guess_video_ext(video_url, content_type)
    key = f"posts/{pk}/video{ext}"

    if not object_exists(minio_client, bucket, key):
        upload_bytes(
            minio_client, bucket, key, data,
            content_type.split(";", 1)[0].strip() or "video/mp4",
        )
        print(f"  [reel {pk}] uploaded {len(data) / 1024 / 1024:.1f} MiB -> {key}")
    else:
        print(f"  [reel {pk}] {key} already in storage, reusing")

    _finalize_reel_archive(conn, minio_client, bucket, pk, key, video_key)
    return "done"


def _worker_loop(worker_id: int) -> None:
    conn = get_conn()
    print(f"[reel-worker-{worker_id}] started", flush=True)
    try:
        while not _shutdown.is_set():
            job = _claim_job(conn)
            if job is None:
                _shutdown.wait(POLL_SECONDS)
                continue
            print(
                f"[reel-worker-{worker_id}] claimed job {job['id']}"
                f" (post {job['saved_post_pk']}, attempt {job['attempts']})",
                flush=True,
            )
            try:
                outcome = process_reel_job(conn, job)
                _mark_job(conn, job["id"], outcome)
                print(f"[reel-worker-{worker_id}] job {job['id']} -> {outcome}", flush=True)
            except VideoTooLargeError as exc:
                _mark_job(conn, job["id"], "skipped", error=str(exc))
                print(f"[reel-worker-{worker_id}] job {job['id']} skipped: {exc}", flush=True)
            except Exception as exc:
                if job["attempts"] >= MAX_ATTEMPTS:
                    _mark_job(conn, job["id"], "failed", error=str(exc))
                    print(
                        f"[reel-worker-{worker_id}] job {job['id']} FAILED"
                        f" after {job['attempts']} attempts: {exc}",
                        flush=True,
                    )
                else:
                    _mark_job(conn, job["id"], "pending", error=str(exc))
                    print(
                        f"[reel-worker-{worker_id}] job {job['id']} will retry: {exc}",
                        flush=True,
                    )
    finally:
        conn.close()
    print(f"[reel-worker-{worker_id}] stopped", flush=True)


def main() -> int:
    def _handle_signal(signum, _frame):
        print(f"[reel-worker] signal {signum}, draining...", flush=True)
        _shutdown.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    print(
        f"[reel-worker] starting with {THREADS} threads"
        f" (max {MAX_VIDEO_BYTES / 1024 / 1024:.0f} MiB per video)",
        flush=True,
    )
    conn = get_conn()
    try:
        recovered = _recover_stale_processing(conn)
    finally:
        conn.close()
    if recovered:
        print(
            f"[reel-worker] recovered {recovered} stale 'processing' job(s)"
            " from a previous run",
            flush=True,
        )
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=THREADS, thread_name_prefix="reel"
    ) as executor:
        futures = [executor.submit(_worker_loop, i) for i in range(THREADS)]
        try:
            concurrent.futures.wait(futures)
        finally:
            _shutdown.set()
    errors = [f.exception() for f in futures if f.exception() is not None]
    for exc in errors:
        print(f"[reel-worker] worker crashed: {exc}", flush=True)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
