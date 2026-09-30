"""Media worker for X / Threads social posts: download images to Storj S3.

Videos are NOT downloaded — their CDN URLs are kept as-is in the media JSONB
to avoid filling object storage with large files. Only images (kind=photo)
are fetched and uploaded.

The worker is idempotent: if a media item already has a ``storage_key`` it
is skipped, and if the object already exists in the bucket it is recorded
without re-downloading.
"""
from __future__ import annotations

import json
import os
from typing import Any

from psycopg.types.json import Jsonb

from ingest_hub.db import get_conn
from ingest_hub.media.download import _DEFAULT_UA, download_social_image, guess_ext
from ingest_hub.media.models import MediaStats
from ingest_hub.media.storage import ensure_bucket, get_minio_client, object_exists, upload_bytes


def process_social_media(
    platform: str,
    thread_root_id: str,
    *,
    force: bool = False,
    dry_run: bool = False,
    bucket: str | None = None,
    timeout_seconds: float | None = None,
) -> MediaStats:
    """Download images for all posts in a thread and upload to Storj.

    Iterates every row in the thread (root + children), reads the ``media``
    JSONB array, downloads each photo, uploads to Storj, and writes the
    ``storage_key`` back into the media item.  Videos/gifs are skipped.
    """
    _bucket = bucket or os.environ.get("MINIO_BUCKET", "ig-saves")
    _timeout = (
        timeout_seconds
        if timeout_seconds is not None
        else float(os.environ.get("MEDIA_TIMEOUT_SECONDS", "20"))
    )
    _ua = os.environ.get("MEDIA_USER_AGENT", _DEFAULT_UA)

    stats = MediaStats()

    try:
        minio_client = get_minio_client()
        if not dry_run:
            ensure_bucket(minio_client, _bucket)
    except Exception as exc:
        print(f"[social-media] MinIO unavailable: {exc}")
        return stats

    conn = get_conn()
    try:
        conn.autocommit = True

        # Fetch all posts in the thread (root-first).
        with conn.cursor() as cur:
            cur.execute(
                """SELECT post_id, media FROM social_posts
                     WHERE platform = %s AND thread_root_id = %s
                  ORDER BY position_in_thread""",
                (platform, thread_root_id),
            )
            rows = cur.fetchall()

        for post_id, media_raw in rows:
            media_items = _parse_media(media_raw)
            if not media_items:
                continue

            updated = False
            for idx, item in enumerate(media_items):
                if not isinstance(item, dict):
                    continue

                kind = (item.get("kind") or "").lower()
                if kind != "photo":
                    continue

                # Idempotent: skip if already has a storage_key.
                if item.get("storage_key") and not force:
                    stats.images_skipped_existing += 1
                    continue

                url = item.get("url") or item.get("thumbnail_url")
                if not url:
                    continue

                base_key = f"social/{platform}/{post_id}/{idx}"

                # Check if the object already exists in Storj.
                if not force and not dry_run:
                    existing = _find_existing(minio_client, _bucket, base_key)
                    if existing:
                        item["storage_key"] = existing
                        updated = True
                        stats.images_skipped_existing += 1
                        continue

                # Download the image from the CDN.
                try:
                    data, ct = download_social_image(url, _timeout, _ua)
                except Exception as exc:
                    print(
                        f"[social-media] download failed "
                        f"{platform}:{post_id}/{idx}: {exc}",
                        flush=True,
                    )
                    stats.image_failures += 1
                    continue

                ext = guess_ext(url, ct)
                final_key = base_key + ext

                if not dry_run:
                    try:
                        upload_bytes(
                            minio_client,
                            _bucket,
                            final_key,
                            data,
                            ct.split(";")[0].strip(),
                        )
                    except Exception as exc:
                        print(
                            f"[social-media] upload failed "
                            f"{platform}:{post_id}/{idx}: {exc}",
                            flush=True,
                        )
                        stats.image_failures += 1
                        continue

                item["storage_key"] = final_key
                updated = True
                stats.images_uploaded += 1

            # Write updated media JSONB back to DB.
            if updated and not dry_run:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE social_posts SET media = %s "
                        "WHERE platform = %s AND post_id = %s",
                        (Jsonb(media_items), platform, post_id),
                    )
                    stats.db_updates += 1

    finally:
        conn.close()

    return stats


def _parse_media(raw: Any) -> list[dict] | None:
    """Normalise the media JSONB value into a list of dicts."""
    if raw is None:
        return None
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, list) else None
        except (json.JSONDecodeError, TypeError):
            return None
    return None


def _find_existing(minio_client, bucket: str, base_key: str) -> str | None:
    """Check if an object with any common image extension already exists."""
    for ext in (".jpg", ".png", ".webp", ".gif"):
        candidate = base_key + ext
        if object_exists(minio_client, bucket, candidate):
            return candidate
    return None


def find_threads_needing_media_backfill(conn) -> list[tuple[str, str]]:
    """Return (platform, thread_root_id) threads with photos lacking storage_key.

    Used to backfill posts ingested before the social media worker ran (or
    where it failed). ``process_social_media`` itself is idempotent, so this
    only selects threads that actually have work to do.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT sp.platform, sp.thread_root_id
              FROM social_posts sp,
                   LATERAL jsonb_array_elements(COALESCE(sp.media, '[]'::jsonb)) AS item
             WHERE (item ->> 'kind') = 'photo'
               AND COALESCE(item ->> 'storage_key', '') = ''
               AND COALESCE(item ->> 'url', '') <> ''
             ORDER BY sp.platform, sp.thread_root_id
            """
        )
        return [(row[0], row[1]) for row in cur.fetchall()]
