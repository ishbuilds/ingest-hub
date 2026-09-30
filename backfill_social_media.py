"""backfill_social_media.py — upload X/Threads images for posts ingested before
the social media worker ran (or where it failed).

The worker fires best-effort in-process right after capture; there is no
durable queue, so older rows can have photo items with no ``storage_key``.
This script finds those threads and runs the idempotent worker over them.

Usage:
    uv run backfill_social_media.py --dry-run   # list threads that need work
    uv run backfill_social_media.py             # process them
    uv run backfill_social_media.py --limit 10  # process at most 10 threads
"""
import argparse
import sys

from dotenv import load_dotenv

load_dotenv()

from ingest_hub.db import get_conn
from ingest_hub.media.social_worker import (
    find_threads_needing_media_backfill,
    process_social_media,
)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backfill S3 storage_key for X/Threads photo items missing it"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List threads needing work without downloading/uploading.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Process at most N threads (0 = no limit).",
    )
    args = parser.parse_args()

    conn = get_conn()
    try:
        threads = find_threads_needing_media_backfill(conn)
    finally:
        conn.close()

    if args.limit > 0:
        threads = threads[: args.limit]

    if not threads:
        print("No threads need media backfill.")
        return

    print(f"{len(threads)} thread(s) with photos missing storage_key:")
    for platform, thread_root_id in threads:
        print(f"  {platform}:{thread_root_id}")

    if args.dry_run:
        print("dry run: no downloads/uploads performed")
        return

    total_up = total_skip = total_fail = 0
    for platform, thread_root_id in threads:
        try:
            stats = process_social_media(platform, thread_root_id)
        except Exception as exc:
            print(f"[backfill] {platform}:{thread_root_id} error: {exc}", flush=True)
            continue
        total_up += stats.images_uploaded
        total_skip += stats.images_skipped_existing
        total_fail += stats.image_failures
        print(
            f"[backfill] {platform}:{thread_root_id} "
            f"uploaded={stats.images_uploaded} "
            f"skipped={stats.images_skipped_existing} "
            f"failures={stats.image_failures}",
            flush=True,
        )

    print(
        f"Done. uploaded={total_up} skipped={total_skip} failures={total_fail}"
    )


if __name__ == "__main__":
    sys.exit(main())
