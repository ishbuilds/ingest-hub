"""media_worker.py — download and store post media to MinIO.

Can be used two ways:
  1. Standalone CLI  — uv run media_worker.py [--post-pks PKS] [--dry-run]
  2. Library import  — from media_worker import process_post_media
                       (called by capture.py after every successful ingest)

Flow for each post/resource image:
  1. Read stored thumbnail_url / video_url from DB.
  2. Attempt download with browser-like headers.
  3. On HTTP 403 (expired CDN URL):
       a. Re-fetch media metadata from Instagram via instagrapi.
       b. Upsert fresh URLs back to DB.
       c. Retry the download once with the fresh URL.
  4. Upload image bytes to MinIO under a stable key.
  5. Write a JSON placeholder to MinIO for videos (no download yet).
  6. Update storage_bucket, storage_thumbnail_key, storage_video_key columns
     (and legacy local_thumbnail_path / local_video_path aliases) with the
     object key.
  7. Throttle between calls with random delay from env vars.

MinIO object key layout:
  posts/{pk}/thumbnail.jpg          — post thumbnail
  posts/{pk}/video.placeholder.json — video source URL record
  resources/{pk}/{pos}/thumbnail.jpg
  resources/{pk}/{pos}/video.placeholder.json
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone

# Ensure every print() flushes immediately even when stdout is not a TTY
# (e.g. piped output, VS Code terminal, nohup).
sys.stdout.reconfigure(line_buffering=True)
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

from dotenv import load_dotenv

load_dotenv()

# ── MinIO helpers ──────────────────────────────────────────────────────────────

def _get_minio_client():
    from minio import Minio
    endpoint  = os.environ.get("MINIO_ENDPOINT", "localhost:9000")
    access_key = os.environ["MINIO_ACCESS_KEY"]
    secret_key = os.environ["MINIO_SECRET_KEY"]
    secure    = os.environ.get("MINIO_SECURE", "false").lower() in ("1", "true", "yes")
    return Minio(endpoint, access_key=access_key, secret_key=secret_key, secure=secure)


def _ensure_bucket(client, bucket: str) -> None:
    if not client.bucket_exists(bucket):
        client.make_bucket(bucket)


def _upload_bytes(client, bucket: str, key: str, data: bytes, content_type: str) -> None:
    client.put_object(bucket, key, BytesIO(data), length=len(data), content_type=content_type)


def _object_exists(client, bucket: str, key: str) -> bool:
    try:
        client.stat_object(bucket, key)
        return True
    except Exception:
        return False


# ── CDN URL helpers ────────────────────────────────────────────────────────────

_IMAGE_CT_TO_EXT: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "image/bmp": ".bmp",
}

_ALLOWED_IMG_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif", ".bmp"}


def _guess_ext(url: str, content_type: str | None) -> str:
    if content_type:
        base = content_type.split(";", 1)[0].strip().lower()
        if base in _IMAGE_CT_TO_EXT:
            return _IMAGE_CT_TO_EXT[base]
    suffix = Path(urlparse(url).path).suffix.lower()
    if suffix in _ALLOWED_IMG_EXTS:
        return ".jpg" if suffix == ".jpeg" else suffix
    return ".jpg"


def _extract_ig_cdn_expiry(url: str) -> datetime | None:
    query = parse_qs(urlparse(url).query)
    raw = (query.get("oe") or query.get("e") or [None])[0]
    if not raw:
        return None
    candidate = raw.strip()
    for prefix in ("0x", "0X"):
        if candidate.startswith(prefix):
            candidate = candidate[len(prefix):]
    for base in (16, 10):
        try:
            ts = int(candidate, base)
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            continue
    return None


def _build_403_hint(url: str) -> str:
    expiry = _extract_ig_cdn_expiry(url)
    if expiry:
        now = datetime.now(timezone.utc)
        if expiry <= now:
            return f"CDN signature expired at {expiry.isoformat()} — URL refresh needed."
        return f"CDN signature valid until {expiry.isoformat()} but access denied (permissions/anti-hotlink)."
    return "CDN URL may be stale or post is not accessible."


# ── Image download ─────────────────────────────────────────────────────────────

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def _download_image_bytes(
    url: str,
    timeout_s: float,
    user_agent: str,
    *,
    authenticated: bool = False,
) -> tuple[bytes, str]:
    """Download image bytes, optionally including the fallback session."""
    headers = {
        "User-Agent": user_agent,
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.instagram.com/",
        "Origin": "https://www.instagram.com",
        "Cache-Control": "no-cache",
    }
    if authenticated:
        session_id = os.environ.get("INSTAGRAM_SESSION_ID", "").strip()
        if session_id:
            headers["Cookie"] = f"sessionid={session_id}"
    try:
        with urlopen(Request(url, headers=headers), timeout=timeout_s) as resp:
            ct = resp.headers.get("Content-Type", "image/jpeg")
            base_ct = ct.split(";", 1)[0].strip().lower()
            if base_ct and not base_ct.startswith("image/"):
                raise ValueError(f"Unexpected Content-Type: {base_ct!r}")
            data = resp.read()
            if not data:
                raise ValueError("Empty response body")
            return data, ct
    except HTTPError as exc:
        if exc.code == 403:
            raise PermissionError(f"HTTP 403 — {_build_403_hint(url)}") from exc
        raise


def _download_image_public_first(
    url: str, timeout_s: float, user_agent: str
) -> tuple[bytes, str]:
    """Download without credentials, retrying a 403 with the session cookie."""
    try:
        return _download_image_bytes(url, timeout_s, user_agent)
    except PermissionError:
        if not os.environ.get("INSTAGRAM_SESSION_ID", "").strip():
            raise
        print("  Public CDN access denied; trying authenticated fallback...")
        return _download_image_bytes(
            url,
            timeout_s,
            user_agent,
            authenticated=True,
        )


# ── Instagram refresh ──────────────────────────────────────────────────────────

def _refresh_post_from_ig(post_pk: int, code: str) -> dict | None:
    """Re-fetch metadata public-first, upsert it, and return the fresh row."""
    from db import get_conn, upsert_media, upsert_resources, build_media_row
    from instagram_access import fetch_media_by_pk

    try:
        media = fetch_media_by_pk(post_pk)
    except Exception as exc:
        print(f"  [refresh pk={post_pk}] Instagram fetch failed: {exc}")
        return None

    try:
        conn = get_conn()
        try:
            conn.autocommit = True
            upsert_media(conn, media)
            upsert_resources(conn, post_pk, media)
        finally:
            conn.close()
    except Exception as exc:
        print(f"  [refresh pk={post_pk}] DB upsert failed: {exc}")
        return None

    return build_media_row(media)


# ── DB queries ─────────────────────────────────────────────────────────────────

def _fetch_post_rows(
    conn, limit: int, post_pks: list[int] | None = None, failed_only: bool = False
) -> list[tuple]:
    sql = (
        "SELECT pk, code, media_type, thumbnail_url, video_url, "
        "local_thumbnail_path, local_video_path "
        "FROM saved_posts WHERE (thumbnail_url IS NOT NULL OR video_url IS NOT NULL)"
    )
    params: list[object] = []
    if post_pks:
        sql += " AND pk = ANY(%s)"
        params.append(post_pks)
    if failed_only:
        sql += " AND local_thumbnail_path IS NULL"
    sql += " ORDER BY first_seen_at DESC"
    if limit > 0:
        sql += " LIMIT %s"
        params.append(limit)
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def _fetch_resource_rows(
    conn, limit: int, post_pks: list[int] | None = None, failed_only: bool = False
) -> list[tuple]:
    sql = (
        "SELECT id, post_pk, position, media_type, thumbnail_url, video_url, "
        "local_thumbnail_path, local_video_path "
        "FROM saved_post_resources WHERE (thumbnail_url IS NOT NULL OR video_url IS NOT NULL)"
    )
    params: list[object] = []
    if post_pks:
        sql += " AND post_pk = ANY(%s)"
        params.append(post_pks)
    if failed_only:
        sql += " AND local_thumbnail_path IS NULL"
    sql += " ORDER BY post_pk DESC, position ASC"
    if limit > 0:
        sql += " LIMIT %s"
        params.append(limit)
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def _update_post_keys(
    conn,
    post_pk: int,
    bucket: str,
    thumb_key: str | None,
    video_key: str | None,
) -> None:
    clauses = ["downloaded_at = now()"]
    vals: list[object] = []
    if thumb_key or video_key:
        clauses.append("storage_bucket = %s")
        vals.append(bucket)
    if thumb_key:
        clauses.extend([
            "storage_thumbnail_key = %s",
            "local_thumbnail_path = %s",
        ])
        vals.extend([thumb_key, thumb_key])
    if video_key:
        clauses.extend([
            "storage_video_key = %s",
            "local_video_path = %s",
        ])
        vals.extend([video_key, video_key])
    if len(clauses) == 1:
        return
    vals.append(post_pk)
    with conn.cursor() as cur:
        cur.execute(f"UPDATE saved_posts SET {', '.join(clauses)} WHERE pk = %s", vals)


def _update_resource_keys(
    conn,
    rid: int,
    bucket: str,
    thumb_key: str | None,
    video_key: str | None,
) -> None:
    clauses: list[str] = []
    vals: list[object] = []
    if thumb_key or video_key:
        clauses.append("storage_bucket = %s")
        vals.append(bucket)
    if thumb_key:
        clauses.extend([
            "storage_thumbnail_key = %s",
            "local_thumbnail_path = %s",
        ])
        vals.extend([thumb_key, thumb_key])
    if video_key:
        clauses.extend([
            "storage_video_key = %s",
            "local_video_path = %s",
        ])
        vals.extend([video_key, video_key])
    if not clauses:
        return
    vals.append(rid)
    with conn.cursor() as cur:
        cur.execute(f"UPDATE saved_post_resources SET {', '.join(clauses)} WHERE id = %s", vals)


# ── Stats ──────────────────────────────────────────────────────────────────────

@dataclass
class MediaStats:
    posts_seen: int = 0
    resources_seen: int = 0
    images_uploaded: int = 0
    images_skipped_existing: int = 0
    image_failures: int = 0
    refreshes_attempted: int = 0
    refreshes_succeeded: int = 0
    video_placeholders_written: int = 0
    videos_skipped_existing: int = 0
    db_updates: int = 0
    sleeps_applied: int = 0
    sleep_total_seconds: float = 0.0


# ── Throttle ──────────────────────────────────────────────────────────────────

def _apply_delay(min_s: float, max_s: float, stats: MediaStats | None = None) -> None:
    if max_s <= 0:
        return
    delay = random.uniform(min_s, max_s)
    time.sleep(delay)
    if stats:
        stats.sleeps_applied += 1
        stats.sleep_total_seconds += delay


# ── Per-asset handlers ─────────────────────────────────────────────────────────

def _save_thumbnail(
    *,
    minio_client,
    bucket: str,
    base_key: str,
    url: str,
    post_pk: int,
    code: str,
    timeout_s: float,
    user_agent: str,
    force: bool,
    dry_run: bool,
    stats: MediaStats,
) -> str | None:
    """Download image URL and upload to MinIO. Returns final object key or None."""
    # Check existing (skip unless --force)
    if not force and not dry_run:
        # Try to find existing key with any extension
        for ext in (".jpg", ".png", ".webp"):
            candidate = base_key + ext
            if _object_exists(minio_client, bucket, candidate):
                stats.images_skipped_existing += 1
                return candidate

    try:
        data, ct = _download_image_public_first(url, timeout_s, user_agent)
    except PermissionError:
        # 403 — try to refresh from Instagram
        print(f"  [post {post_pk}] 403 on thumbnail — refreshing from Instagram...")
        stats.refreshes_attempted += 1
        if dry_run:
            print(f"  [post {post_pk}] dry-run: skipping refresh.")
            stats.image_failures += 1
            return None
        refreshed = _refresh_post_from_ig(post_pk, code)
        fresh_url = (refreshed or {}).get("thumbnail_url") or url
        if fresh_url == url:
            print(f"  [post {post_pk}] Refresh returned same or no URL.")
            stats.image_failures += 1
            return None
        stats.refreshes_succeeded += 1
        try:
            data, ct = _download_image_public_first(fresh_url, timeout_s, user_agent)
        except Exception as retry_exc:
            print(f"  [post {post_pk}] Retry after refresh failed: {retry_exc}")
            stats.image_failures += 1
            return None
    except Exception as exc:
        print(f"  [post {post_pk}] Thumbnail download failed: {exc}")
        stats.image_failures += 1
        return None

    ext = _guess_ext(url, ct)
    final_key = base_key + ext

    if not dry_run:
        try:
            _upload_bytes(minio_client, bucket, final_key, data, ct.split(";")[0].strip())
        except Exception as exc:
            print(f"  [post {post_pk}] MinIO upload failed: {exc}")
            stats.image_failures += 1
            return None

    stats.images_uploaded += 1
    return final_key


def _save_video_placeholder(
    *,
    minio_client,
    bucket: str,
    key: str,
    video_url: str,
    post_pk: int,
    force: bool,
    dry_run: bool,
    stats: MediaStats,
) -> str | None:
    """Write a JSON placeholder for videos to MinIO. Returns key or None."""
    if not force and not dry_run and _object_exists(minio_client, bucket, key):
        stats.videos_skipped_existing += 1
        return key

    payload = json.dumps(
        {
            "type": "video_placeholder",
            "source_url": video_url,
            "created_at": datetime.now(timezone.utc).isoformat(),
        },
        indent=2,
    ).encode()

    if not dry_run:
        try:
            _upload_bytes(minio_client, bucket, key, payload, "application/json")
        except Exception as exc:
            print(f"  [post {post_pk}] MinIO placeholder upload failed: {exc}")
            return None

    stats.video_placeholders_written += 1
    return key


# ── Public single-post API (called from capture.py) ───────────────────────────

def process_post_media(
    post_pk: int,
    *,
    force: bool = False,
    dry_run: bool = False,
    bucket: str | None = None,
    delay_min_seconds: float | None = None,
    delay_max_seconds: float | None = None,
    timeout_seconds: float | None = None,
) -> MediaStats:
    """Process all media for a single post: thumbnail, carousel slides, video placeholder.

    Designed to be called from capture.py after every successful ingest.
    Safe to call multiple times (idempotent — skips already-uploaded objects).
    """
    from db import get_conn

    _bucket      = bucket or os.environ.get("MINIO_BUCKET", "ig-saves")
    _delay_min   = delay_min_seconds   if delay_min_seconds   is not None else float(os.environ.get("MEDIA_DELAY_MIN_SECONDS", "0"))
    _delay_max   = delay_max_seconds   if delay_max_seconds   is not None else float(os.environ.get("MEDIA_DELAY_MAX_SECONDS", "0"))
    _timeout     = timeout_seconds     if timeout_seconds     is not None else float(os.environ.get("MEDIA_TIMEOUT_SECONDS", "20"))
    _ua          = os.environ.get("MEDIA_USER_AGENT", _DEFAULT_UA)

    stats = MediaStats()

    try:
        minio_client = _get_minio_client()
        if not dry_run:
            _ensure_bucket(minio_client, _bucket)
    except Exception as exc:
        print(f"[media_worker] MinIO unavailable: {exc}")
        return stats

    conn = get_conn()
    try:
        conn.autocommit = True
        code: str = ""

        # ── Post thumbnail / video ─────────────────────────────────────────────
        for row in _fetch_post_rows(conn, limit=1, post_pks=[post_pk]):
            pk, code, _mt, thumb_url, vid_url, _lt, _lv = row
            stats.posts_seen += 1
            new_thumb = new_vid = None

            if thumb_url:
                new_thumb = _save_thumbnail(
                    minio_client=minio_client, bucket=_bucket,
                    base_key=f"posts/{pk}/thumbnail",
                    url=thumb_url, post_pk=int(pk), code=code,
                    timeout_s=_timeout, user_agent=_ua,
                    force=force, dry_run=dry_run, stats=stats,
                )
                _apply_delay(_delay_min, _delay_max, stats)

            if vid_url:
                new_vid = _save_video_placeholder(
                    minio_client=minio_client, bucket=_bucket,
                    key=f"posts/{pk}/video.placeholder.json",
                    video_url=vid_url, post_pk=int(pk),
                    force=force, dry_run=dry_run, stats=stats,
                )

            if (new_thumb or new_vid) and not dry_run:
                _update_post_keys(conn, int(pk), _bucket, new_thumb, new_vid)
                stats.db_updates += 1

        # ── Carousel slides ────────────────────────────────────────────────────
        for row in _fetch_resource_rows(conn, limit=0, post_pks=[post_pk]):
            rid, rpk, pos, _mt, thumb_url, vid_url, _lt, _lv = row
            stats.resources_seen += 1
            new_thumb = new_vid = None

            if thumb_url:
                new_thumb = _save_thumbnail(
                    minio_client=minio_client, bucket=_bucket,
                    base_key=f"resources/{rpk}/{pos}/thumbnail",
                    url=thumb_url, post_pk=int(rpk), code=code,
                    timeout_s=_timeout, user_agent=_ua,
                    force=force, dry_run=dry_run, stats=stats,
                )
                _apply_delay(_delay_min, _delay_max, stats)

            if vid_url:
                new_vid = _save_video_placeholder(
                    minio_client=minio_client, bucket=_bucket,
                    key=f"resources/{rpk}/{pos}/video.placeholder.json",
                    video_url=vid_url, post_pk=int(rpk),
                    force=force, dry_run=dry_run, stats=stats,
                )

            if (new_thumb or new_vid) and not dry_run:
                _update_resource_keys(conn, int(rid), _bucket, new_thumb, new_vid)
                stats.db_updates += 1

    finally:
        conn.close()

    return stats


# ── Batch CLI entry point ──────────────────────────────────────────────────────

def run_media_worker(
    *,
    posts_limit: int,
    resources_limit: int,
    post_pks: list[int] | None,
    force: bool,
    dry_run: bool,
    failed_only: bool,
    bucket: str,
    delay_min_seconds: float,
    delay_max_seconds: float,
    timeout_seconds: float,
    user_agent: str,
) -> MediaStats:
    """Process posts in bulk from DB. Used by the CLI."""
    from db import get_conn

    stats = MediaStats()

    try:
        minio_client = _get_minio_client()
        if not dry_run:
            _ensure_bucket(minio_client, bucket)
    except Exception as exc:
        print(f"[media_worker] MinIO unavailable: {exc}")
        return stats

    conn = get_conn()
    try:
        conn.autocommit = True
        post_rows = _fetch_post_rows(conn, posts_limit, post_pks=post_pks, failed_only=failed_only)

        # ── Posts ──────────────────────────────────────────────────────────────
        for row in post_rows:
            pk, code, _mt, thumb_url, vid_url, _lt, _lv = row
            stats.posts_seen += 1
            new_thumb = new_vid = None
            print(f"  [post {pk}] processing...", flush=True)

            if thumb_url:
                uploaded_before = stats.images_uploaded
                new_thumb = _save_thumbnail(
                    minio_client=minio_client, bucket=bucket,
                    base_key=f"posts/{pk}/thumbnail",
                    url=thumb_url, post_pk=int(pk), code=code,
                    timeout_s=timeout_seconds, user_agent=user_agent,
                    force=force, dry_run=dry_run, stats=stats,
                )
                if not dry_run and stats.images_uploaded > uploaded_before:
                    _apply_delay(delay_min_seconds, delay_max_seconds, stats)

            if vid_url:
                new_vid = _save_video_placeholder(
                    minio_client=minio_client, bucket=bucket,
                    key=f"posts/{pk}/video.placeholder.json",
                    video_url=vid_url, post_pk=int(pk),
                    force=force, dry_run=dry_run, stats=stats,
                )

            if (new_thumb or new_vid) and not dry_run:
                _update_post_keys(conn, int(pk), bucket, new_thumb, new_vid)
                stats.db_updates += 1

        # ── Carousel resources ─────────────────────────────────────────────────
        pk_to_code = {r[0]: r[1] for r in post_rows}
        for row in _fetch_resource_rows(conn, resources_limit, post_pks=post_pks, failed_only=failed_only):
            rid, rpk, pos, _mt, thumb_url, vid_url, _lt, _lv = row
            code = pk_to_code.get(rpk, str(rpk))
            stats.resources_seen += 1
            new_thumb = new_vid = None
            print(f"  [resource {rid} post={rpk} pos={pos}] processing...", flush=True)

            if thumb_url:
                uploaded_before = stats.images_uploaded
                new_thumb = _save_thumbnail(
                    minio_client=minio_client, bucket=bucket,
                    base_key=f"resources/{rpk}/{pos}/thumbnail",
                    url=thumb_url, post_pk=int(rpk), code=code,
                    timeout_s=timeout_seconds, user_agent=user_agent,
                    force=force, dry_run=dry_run, stats=stats,
                )
                if not dry_run and stats.images_uploaded > uploaded_before:
                    _apply_delay(delay_min_seconds, delay_max_seconds, stats)

            if vid_url:
                new_vid = _save_video_placeholder(
                    minio_client=minio_client, bucket=bucket,
                    key=f"resources/{rpk}/{pos}/video.placeholder.json",
                    video_url=vid_url, post_pk=int(rpk),
                    force=force, dry_run=dry_run, stats=stats,
                )

            if (new_thumb or new_vid) and not dry_run:
                _update_resource_keys(conn, int(rid), bucket, new_thumb, new_vid)
                stats.db_updates += 1

    finally:
        conn.close()

    return stats


# ── CLI ────────────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=(
            "Download post images → upload to MinIO.  "
            "Write placeholder JSON for videos."
        )
    )
    p.add_argument("--bucket",           default=os.environ.get("MINIO_BUCKET", "ig-saves"))
    p.add_argument("--timeout-seconds",  type=float, default=float(os.environ.get("MEDIA_TIMEOUT_SECONDS", "20")))
    p.add_argument("--delay-min-seconds",type=float, default=float(os.environ.get("MEDIA_DELAY_MIN_SECONDS", "0")), help="Min random delay between image downloads")
    p.add_argument("--delay-max-seconds",type=float, default=float(os.environ.get("MEDIA_DELAY_MAX_SECONDS", "0")), help="Max random delay between image downloads")
    p.add_argument("--posts-limit",      type=int, default=0, help="Max posts to process (0 = all)")
    p.add_argument("--resources-limit",  type=int, default=0, help="Max carousel resource rows to process in resource-only sweep (0 = all)")
    p.add_argument("--post-pks",         default="", help="Comma-separated post PKs to process only those posts")
    p.add_argument("--force",            action="store_true", help="Re-upload even when object already exists in MinIO")
    p.add_argument("--failed-only",      action="store_true", help="Only process posts/resources with no uploaded thumbnail yet")
    p.add_argument("--dry-run",          action="store_true", help="Simulate without uploading or writing to DB")
    return p


if __name__ == "__main__":
    parser = _build_parser()
    args = parser.parse_args()

    if args.delay_min_seconds < 0 or args.delay_max_seconds < 0:
        parser.error("delay seconds must be >= 0")
    if args.delay_max_seconds > 0 and args.delay_max_seconds < args.delay_min_seconds:
        parser.error("--delay-max-seconds must be >= --delay-min-seconds")

    post_pks: list[int] | None = None
    if args.post_pks:
        try:
            post_pks = [int(x.strip()) for x in args.post_pks.split(",") if x.strip()]
        except ValueError:
            parser.error("--post-pks must be comma-separated integers")
        if not post_pks:
            parser.error("--post-pks: no valid IDs found")

    ua = os.environ.get("MEDIA_USER_AGENT", _DEFAULT_UA)

    stats = run_media_worker(
        posts_limit=args.posts_limit,
        resources_limit=args.resources_limit,
        post_pks=post_pks,
        force=args.force,
        dry_run=args.dry_run,
        failed_only=args.failed_only,
        bucket=args.bucket,
        delay_min_seconds=args.delay_min_seconds,
        delay_max_seconds=args.delay_max_seconds,
        timeout_seconds=args.timeout_seconds,
        user_agent=ua,
    )

    print("\nMedia worker complete")
    print(f"  posts_seen              = {stats.posts_seen}")
    print(f"  resources_seen          = {stats.resources_seen}")
    print(f"  images_uploaded         = {stats.images_uploaded}")
    print(f"  images_skipped_existing = {stats.images_skipped_existing}")
    print(f"  image_failures          = {stats.image_failures}")
    print(f"  refreshes_attempted     = {stats.refreshes_attempted}")
    print(f"  refreshes_succeeded     = {stats.refreshes_succeeded}")
    print(f"  video_placeholders      = {stats.video_placeholders_written}")
    print(f"  videos_skipped_existing = {stats.videos_skipped_existing}")
    print(f"  db_updates              = {stats.db_updates}")
    print(f"  sleeps_applied          = {stats.sleeps_applied}")
    print(f"  sleep_total_seconds     = {stats.sleep_total_seconds:.1f}s")
