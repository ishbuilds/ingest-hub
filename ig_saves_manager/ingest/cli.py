"""Ingest CLI entry point."""
import argparse
import sys

from ig_saves_manager.ingest.pipeline import ingest_instagram_url


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingest an Instagram URL")
    parser.add_argument("--url", required=True, help="Instagram post/reel URL")
    parser.add_argument("--collection", default=None, help="Collection name (default: Inbox)")
    parser.add_argument("--create", action="store_true", help="Create collection if it doesn't exist")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and classify but write nothing to DB")
    args = parser.parse_args()

    result = ingest_instagram_url(
        args.url,
        collection_name=args.collection,
        create_collection=args.create,
        source="api",
        dry_run=args.dry_run,
    )
    if result.ok:
        if result.dry_run:
            print(f"[DRY RUN] Would save to {result.collection_name}")
            print(f"pk={result.pk} code={result.code}")
        else:
            print(f"Saved to {result.collection_name}")
            print(f"pk={result.pk} code={result.code} already_existed={result.already_existed}")
    else:
        print(f"Error: {result.error}")
        sys.exit(1)


if __name__ == "__main__":
    main()
