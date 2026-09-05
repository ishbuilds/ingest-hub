"""Media worker orchestration: download thumbnails and store video placeholders."""
from __future__ import annotations

import json
import os
import random
import time
from datetime import datetime, timezone

from ig_saves_manager.db import get_conn, upsert_media, upsert_resources, build_media_row
from ig_saves_manager.instagram_access import fetch_media_by_pk
from ig_saves_manager.media.download import build_403_hint, download_image_public_first, guess_ext
from ig_saves_manager.media.models import MediaStats
from ig_saves_manager.media.storage import ensure_bucket, get_minio_client, object_exists, upload_bytes


def _refresh_post_from_ig(post_pk: int, code: str) -> dict | None:
    """Re-fetch metadata public-first, upsert it, and return the fresh row."""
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


def _fetch_post_rows(
    conn, limit: int, post_pks: list[int] | None = None, failed_only: bool = False,
    include_skipped: bool = False,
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
    if not include_skipped:
        sql += " AND NOT media_skipped"
    sql += " ORDER BY first_seen_at DESC"
    if limit > 0:
        sql += " LIMIT %s"
        params.append(limit)
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def _fetch_resource_rows(
    conn, limit: int, post_pks: list[int] | None = None, failed_only: bool = False,
    include_skipped: bool = False,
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
    if not include_skipped:
        sql += " AND NOT media_skipped"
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


def _apply_delay(min_s: float, max_s: float, stats: MediaStats | None = None) -> None:
    if max_s <= 0:
        return
    delay = random.uniform(min_s, max_s)
    time.sleep(delay)
    if stats:
        stats.sleeps_applied += 1
        stats.sleep_total_seconds += delay


def _mark_post_skipped(conn, post_pk: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE saved_posts SET media_skipped = TRUE WHERE pk = %s",
            (post_pk,),
        )


def _mark_resource_skipped(conn, rid: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE saved_post_resources SET media_skipped = TRUE WHERE id = %s",
            (rid,),
        )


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
    conn=None,
    resource_id: int | None = None,
) -> str | None:
    """Download image URL and upload to MinIO. Returns final object key or None."""
    if not force and not dry_run:
        for ext in (".jpg", ".png", ".webp"):
            candidate = base_key + ext
            if object_exists(minio_client, bucket, candidate):
                stats.images_skipped_existing += 1
                return candidate

    try:
        data, ct = download_image_public_first(url, timeout_s, user_agent)
    except PermissionError:
        print(f"  [post {post_pk}] 403 on thumbnail — refreshing from Instagram...")
        stats.refreshes_attempted += 1
        if dry_run:
            print(f"  [post {post_pk}] dry-run: skipping refresh.")
            stats.image_failures += 1
            return None
        refreshed = _refresh_post_from_ig(post_pk, code)
        fresh_url = (refreshed or {}).get("thumbnail_url") or url
        if fresh_url == url:
            print(f"  [post {post_pk}] Refresh returned same or no URL. Marking as permanently skipped.")
            stats.image_failures += 1
            if conn is not None and not dry_run:
                if resource_id is not None:
                    _mark_resource_skipped(conn, resource_id)
                else:
                    _mark_post_skipped(conn, post_pk)
                stats.media_skipped += 1
            return None
        stats.refreshes_succeeded += 1
        try:
            data, ct = download_image_public_first(fresh_url, timeout_s, user_agent)
        except Exception as retry_exc:
            print(f"  [post {post_pk}] Retry after refresh failed: {retry_exc}. Marking as permanently skipped.")
            stats.image_failures += 1
            if conn is not None and not dry_run:
                if resource_id is not None:
                    _mark_resource_skipped(conn, resource_id)
                else:
                    _mark_post_skipped(conn, post_pk)
                stats.media_skipped += 1
            return None
    except Exception as exc:
        print(f"  [post {post_pk}] Thumbnail download failed: {exc}")
        stats.image_failures += 1
        return None

    ext = guess_ext(url, ct)
    final_key = base_key + ext

    if not dry_run:
        try:
            upload_bytes(minio_client, bucket, final_key, data, ct.split(";")[0].strip())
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
    if not force and not dry_run and object_exists(minio_client, bucket, key):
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
            upload_bytes(minio_client, bucket, key, payload, "application/json")
        except Exception as exc:
            print(f"  [post {post_pk}] MinIO placeholder upload failed: {exc}")
            return None

    stats.video_placeholders_written += 1
    return key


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
    """Process all media for a single post: thumbnail, carousel slides, video placeholder."""
    from ig_saves_manager.media.download import _DEFAULT_UA

    _bucket = bucket or os.environ.get("MINIO_BUCKET", "ig-saves")
    _delay_min = delay_min_seconds if delay_min_seconds is not None else float(os.environ.get("MEDIA_DELAY_MIN_SECONDS", "0"))
    _delay_max = delay_max_seconds if delay_max_seconds is not None else float(os.environ.get("MEDIA_DELAY_MAX_SECONDS", "0"))
    _timeout = timeout_seconds if timeout_seconds is not None else float(os.environ.get("MEDIA_TIMEOUT_SECONDS", "20"))
    _ua = os.environ.get("MEDIA_USER_AGENT", _DEFAULT_UA)

    stats = MediaStats()

    try:
        minio_client = get_minio_client()
        if not dry_run:
            ensure_bucket(minio_client, _bucket)
    except Exception as exc:
        print(f"[media] MinIO unavailable: {exc}")
        return stats

    conn = get_conn()
    try:
        conn.autocommit = True
        code: str = ""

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
                    conn=conn,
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
                    conn=conn, resource_id=int(rid),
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
    include_skipped: bool = False,
) -> MediaStats:
    """Process posts in bulk from DB."""
    from ig_saves_manager.media.download import _DEFAULT_UA

    stats = MediaStats()
    if user_agent is None:
        user_agent = _DEFAULT_UA

    try:
        minio_client = get_minio_client()
        if not dry_run:
            ensure_bucket(minio_client, bucket)
    except Exception as exc:
        print(f"[media] MinIO unavailable: {exc}")
        return stats

    conn = get_conn()
    try:
        conn.autocommit = True
        post_rows = _fetch_post_rows(conn, posts_limit, post_pks=post_pks, failed_only=failed_only, include_skipped=include_skipped or force)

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
                    conn=conn,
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

        pk_to_code = {r[0]: r[1] for r in post_rows}
        for row in _fetch_resource_rows(conn, resources_limit, post_pks=post_pks, failed_only=failed_only, include_skipped=include_skipped or force):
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
                    conn=conn, resource_id=int(rid),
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
