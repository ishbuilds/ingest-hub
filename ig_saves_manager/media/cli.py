"""Media worker CLI entry point."""
from __future__ import annotations

import argparse
import os

from ig_saves_manager.media.download import _DEFAULT_UA
from ig_saves_manager.media.worker import run_media_worker


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=(
            "Download post images → upload to MinIO.  "
            "Write placeholder JSON for videos."
        )
    )
    p.add_argument("--bucket", default=os.environ.get("MINIO_BUCKET", "ig-saves"))
    p.add_argument("--timeout-seconds", type=float, default=float(os.environ.get("MEDIA_TIMEOUT_SECONDS", "20")))
    p.add_argument("--delay-min-seconds", type=float, default=float(os.environ.get("MEDIA_DELAY_MIN_SECONDS", "0")), help="Min random delay between image downloads")
    p.add_argument("--delay-max-seconds", type=float, default=float(os.environ.get("MEDIA_DELAY_MAX_SECONDS", "0")), help="Max random delay between image downloads")
    p.add_argument("--posts-limit", type=int, default=0, help="Max posts to process (0 = all)")
    p.add_argument("--resources-limit", type=int, default=0, help="Max carousel resource rows to process in resource-only sweep (0 = all)")
    p.add_argument("--post-pks", default="", help="Comma-separated post PKs to process only those posts")
    p.add_argument("--force", action="store_true", help="Re-upload even when object already exists in MinIO")
    p.add_argument("--failed-only", action="store_true", help="Only process posts/resources with no uploaded thumbnail yet")
    p.add_argument("--include-skipped", action="store_true", help="Include posts previously marked as permanently skipped (403 failures)")
    p.add_argument("--dry-run", action="store_true", help="Simulate without uploading or writing to DB")
    return p


def main() -> None:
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
        include_skipped=args.include_skipped,
    )

    print("\nMedia worker complete")
    print(f"  posts_seen              = {stats.posts_seen}")
    print(f"  resources_seen          = {stats.resources_seen}")
    print(f"  images_uploaded         = {stats.images_uploaded}")
    print(f"  images_skipped_existing = {stats.images_skipped_existing}")
    print(f"  image_failures          = {stats.image_failures}")
    print(f"  media_skipped           = {stats.media_skipped}")
    print(f"  refreshes_attempted     = {stats.refreshes_attempted}")
    print(f"  refreshes_succeeded     = {stats.refreshes_succeeded}")
    print(f"  video_placeholders      = {stats.video_placeholders_written}")
    print(f"  videos_skipped_existing = {stats.videos_skipped_existing}")
    print(f"  db_updates              = {stats.db_updates}")
    print(f"  sleeps_applied          = {stats.sleeps_applied}")
    print(f"  sleep_total_seconds     = {stats.sleep_total_seconds:.1f}s")


if __name__ == "__main__":
    main()
