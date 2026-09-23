"""reindex.py — re-embed the archive with the currently configured model.

Run this after switching embedding model/provider so every chunk is in the
new model's vector space. For a model with a DIFFERENT dimension, run the
column-dimension migration (ALTER post_chunks.embedding) first and set
EMBEDDING_DIMENSIONS to match.

Usage:
    uv run reindex.py                 # re-embed everything (resumable)
    uv run reindex.py --pending-only  # only embed rows not yet embedded
    uv run reindex.py --batch 200     # batch size for the full sweep
"""
import argparse
import sys

from dotenv import load_dotenv

load_dotenv()

from ig_saves_manager.db import get_conn
from ig_saves_manager.rag import is_configured, index_pending, reindex_all


def main() -> None:
    parser = argparse.ArgumentParser(description="Re-embed the archive into post_chunks")
    parser.add_argument(
        "--pending-only",
        action="store_true",
        help="Only embed rows where embedded_at IS NULL (no invalidation).",
    )
    parser.add_argument(
        "--batch",
        type=int,
        default=100,
        help="Batch size for the sweep (default 100).",
    )
    args = parser.parse_args()

    if not is_configured():
        print("Embeddings not configured — set EMBEDDING_PROVIDER / EMBEDDING_* "
              "(or OPENAI_* / Ollama) in .env.")
        sys.exit(2)

    conn = get_conn()
    try:
        if args.pending_only:
            print("Embedding pending (embedded_at IS NULL) rows…")
            result = index_pending(conn, limit=args.batch)
        else:
            print("Re-embedding the ENTIRE archive with the configured model…")
            result = reindex_all(conn, batch_limit=args.batch)
    finally:
        conn.close()

    if result.get("skipped"):
        print(f"Skipped: {result['skipped']}")
        sys.exit(1)
    print(f"Done. social_posts embedded: {result['social']}, "
          f"saved_posts embedded: {result['saved']}")


if __name__ == "__main__":
    main()
