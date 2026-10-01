"""backfill_reels.py — enqueue reel video jobs for posts ingested before the
reel-worker existed (or where the video was never archived).

Reels whose storage_video_key is missing or still points at the JSON
placeholder left by the thumbnail worker get a pending reel_jobs row; the
reel-worker drains the queue (same code path as new Telegram ingests).

Usage:
    uv run backfill_reels.py --dry-run   # list reels that need work
    uv run backfill_reels.py             # enqueue them
    uv run backfill_reels.py --limit 10  # enqueue at most 10
"""
import argparse
import sys

from dotenv import load_dotenv

load_dotenv()

from ingest_hub.db import get_conn
from ingest_hub.media.reel_worker import enqueue_reel_job


def find_reels_needing_video_backfill(conn, limit: int = 0) -> list[tuple]:
    """Reels (media_type=2) without a real archived video file."""
    sql = (
        "SELECT pk, code, author_username, taken_at"
        " FROM saved_posts"
        " WHERE media_type = 2"
        " AND (storage_video_key IS NULL"
        "      OR storage_video_key LIKE '%%.placeholder.json')"
        " AND NOT media_skipped"
        " ORDER BY first_seen_at DESC"
    )
    params: list[object] = []
    if limit > 0:
        sql += " LIMIT %s"
        params.append(limit)
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Enqueue reel video archival jobs for older reels"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List reels needing work without enqueueing.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Enqueue at most N reels (0 = no limit).",
    )
    args = parser.parse_args()

    conn = get_conn()
    try:
        reels = find_reels_needing_video_backfill(conn, limit=args.limit)
        if not reels:
            print("No reels need video backfill.")
            return

        print(f"{len(reels)} reel(s) without archived video:")
        for pk, code, author, taken_at in reels:
            print(f"  pk={pk} @{author} {code} taken={taken_at}")

        if args.dry_run:
            print("Dry run: nothing enqueued.")
            return

        enqueued = 0
        for pk, _code, _author, _taken in reels:
            try:
                if enqueue_reel_job(conn, int(pk)):
                    enqueued += 1
            except Exception as exc:
                print(f"  pk={pk}: enqueue failed: {exc}", file=sys.stderr)
        conn.commit()
        print(f"Enqueued {enqueued} reel job(s).")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
