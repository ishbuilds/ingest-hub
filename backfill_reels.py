"""backfill_reels.py — enqueue reel video jobs for posts ingested before the
reel-worker existed (or where the video was never archived).

Reels whose storage_video_key is missing or still points at the JSON
placeholder left by the thumbnail worker get a pending reel_jobs row; the
reel-worker drains the queue (same code path as new Telegram ingests).

Usage:
    uv run backfill_reels.py --dry-run          # list reels that need work
    uv run backfill_reels.py                    # enqueue them (skips prior failures)
    uv run backfill_reels.py --limit 10         # enqueue at most 10
    uv run backfill_reels.py --include-failed   # also retry previously failed reels
    uv run backfill_reels.py --collection "Cooking" --limit 100
"""
import argparse
import sys

from dotenv import load_dotenv

load_dotenv()

from ingest_hub.db import get_conn
from ingest_hub.media.reel_worker import enqueue_reel_job


def find_reels_needing_video_backfill(
    conn,
    limit: int = 0,
    collection_name: str | None = None,
    include_failed: bool = False,
) -> list[tuple]:
    """Reels (media_type=2) without a real archived video file.

    Excludes reels that already have an active ('pending'/'processing'),
    'skipped', or (unless ``include_failed`` is True) 'failed' row in
    ``reel_jobs`` so permanently unavailable posts do not block ``--limit``
    batches from reaching older reels.

    When collection_name is given, only reels in that collection (matched
    case-insensitively) are returned.
    """
    params: list[object] = []
    joins = ""
    filters = ""
    if collection_name:
        joins = (
            " JOIN saved_post_collections spc ON spc.post_pk = saved_posts.pk"
            " JOIN collections c ON c.id = spc.collection_id"
        )
        filters = " AND lower(c.name) = lower(%s)"
        params.append(collection_name)
    excluded_statuses = (
        "('pending', 'processing', 'skipped')"
        if include_failed
        else "('pending', 'processing', 'failed', 'skipped')"
    )
    sql = (
        "SELECT pk, code, author_username, taken_at"
        " FROM saved_posts"
        f"{joins}"
        " WHERE media_type = 2"
        " AND (storage_video_key IS NULL"
        "      OR storage_video_key LIKE '%%.placeholder.json')"
        " AND NOT media_skipped"
        " AND NOT EXISTS ("
        "     SELECT 1 FROM reel_jobs rj"
        "      WHERE rj.saved_post_pk = saved_posts.pk"
        f"       AND rj.status IN {excluded_statuses}"
        " )"
        f"{filters}"
        " ORDER BY first_seen_at DESC"
    )
    if limit > 0:
        sql += " LIMIT %s"
        params.append(limit)
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def list_collection_names(conn) -> list[str]:
    """All collection names, for the not-found hint."""
    with conn.cursor() as cur:
        cur.execute("SELECT name FROM collections ORDER BY name")
        return [row[0] for row in cur.fetchall()]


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
    parser.add_argument(
        "--collection",
        type=str,
        default=None,
        help="Only reels in this collection (matched case-insensitively).",
    )
    parser.add_argument(
        "--include-failed",
        action="store_true",
        help="Also re-enqueue reels that previously failed in reel_jobs.",
    )
    args = parser.parse_args()

    conn = get_conn()
    try:
        if args.collection:
            names = list_collection_names(conn)
            if not any(n.lower() == args.collection.lower() for n in names):
                print(f"Collection '{args.collection}' not found.", file=sys.stderr)
                if names:
                    print("Available collections:", file=sys.stderr)
                    for n in names:
                        print(f"  {n}", file=sys.stderr)
                return

        reels = find_reels_needing_video_backfill(
            conn,
            limit=args.limit,
            collection_name=args.collection,
            include_failed=args.include_failed,
        )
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
