"""db.py — connection helper + media upsert helpers.

Same DSN / ssl / prepare_threshold for ingest.py and any future
backfill worker that needs to write to saved_posts.
"""
import os

import psycopg
from psycopg.types.json import Jsonb


def get_conn():
    """Open a psycopg connection with the project-standard settings."""
    return psycopg.connect(
        os.environ["DATABASE_URL"],
        sslmode=os.environ.get("DB_SSLMODE", "require"),
        # Never use server-side prepared statements: they break under
        # pgbouncer-style transaction pooling.
        prepare_threshold=None,
    )


def build_media_row(media) -> dict:
    """Build the saved_posts column dict from an instagrapi Media object.

    Shared by upsert_media (real write) and dry-run dumps.
    """
    raw = media.model_dump(mode="json")
    location = raw.get("location") or {}
    resources = raw.get("resources") or []

    thumbnail_url = raw.get("thumbnail_url")
    if not thumbnail_url and resources:
        thumbnail_url = resources[0].get("thumbnail_url")

    return {
        "pk": raw["pk"],
        "code": raw["code"],
        "ig_url": f"https://www.instagram.com/reel/{raw['code']}/",
        "media_type": raw["media_type"],
        "product_type": raw.get("product_type"),
        "caption": raw.get("caption_text"),
        "taken_at": raw.get("taken_at"),
        "author_ig_pk": str(raw["user"]["pk"]),
        "author_username": raw["user"]["username"],
        "author_full_name": raw["user"].get("full_name"),
        "video_url": raw.get("video_url"),
        "thumbnail_url": thumbnail_url,
        "video_duration": raw.get("video_duration"),
        "has_audio": raw.get("has_audio"),
        "location_name": location.get("name"),
        "raw_json": raw,
    }


def build_resource_rows(media) -> list[dict]:
    """Build saved_post_resources row dicts from a Media object (carousel slides)."""
    raw = media.model_dump(mode="json")
    resources = raw.get("resources") or []
    rows = []
    for position, res in enumerate(resources):
        rows.append({
            "position": position,
            "media_type": res.get("media_type", 1),
            "video_url": res.get("video_url"),
            "thumbnail_url": res.get("thumbnail_url"),
        })
    return rows


def upsert_media(conn, media) -> tuple[int, bool]:
    """Insert or update a single instagrapi Media into saved_posts.

    Returns (pk, inserted) where *inserted* is True for a new row
    and False for an ON-CONFLICT update (detected via xmax = 0).
    """
    row = build_media_row(media)
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO saved_posts (
                pk, code, ig_url, media_type, product_type,
                caption, taken_at,
                author_ig_pk, author_username, author_full_name,
                video_url, thumbnail_url, video_duration, has_audio,
                location_name, raw_json
            ) VALUES (
                %s, %s, %s, %s, %s,
                %s, %s,
                %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s
            )
            ON CONFLICT (pk) DO UPDATE SET
                video_url     = EXCLUDED.video_url,
                thumbnail_url = EXCLUDED.thumbnail_url,
                caption       = EXCLUDED.caption,
                raw_json      = EXCLUDED.raw_json
            RETURNING pk, (xmax = 0) AS inserted
            """,
            (
                row["pk"],
                row["code"],
                row["ig_url"],
                row["media_type"],
                row["product_type"],
                row["caption"],
                row["taken_at"],
                row["author_ig_pk"],
                row["author_username"],
                row["author_full_name"],
                row["video_url"],
                row["thumbnail_url"],
                row["video_duration"],
                row["has_audio"],
                row["location_name"],
                Jsonb(row["raw_json"]),
            ),
        )
        result = cur.fetchone()
        return int(result[0]), bool(result[1])


def upsert_resources(conn, post_pk: int, media) -> None:
    """Explode carousel slides into saved_post_resources (idempotent)."""
    for r in build_resource_rows(media):
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO saved_post_resources
                    (post_pk, position, media_type, video_url, thumbnail_url)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (post_pk, position) DO UPDATE SET
                    video_url     = EXCLUDED.video_url,
                    thumbnail_url = EXCLUDED.thumbnail_url
                """,
                (
                    post_pk,
                    r["position"],
                    r["media_type"],
                    r["video_url"],
                    r["thumbnail_url"],
                ),
            )
