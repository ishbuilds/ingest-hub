"""reel_queue_status.py — one-shot report on the reel video job queue.

Shows per-status job counts and the most recent failures, so the results
of a backfill run (or the live Telegram-triggered queue) are visible
without writing SQL.

Usage:
    uv run reel_queue_status.py
    uv run reel_queue_status.py --failures 20   # show more failed jobs
"""
import argparse
from datetime import datetime, timezone

from dotenv import load_dotenv

load_dotenv()

from ingest_hub.db import get_conn

STATUSES = ("pending", "processing", "done", "failed", "skipped")


def get_status_counts(conn) -> dict:
    """Job counts per status (zero-filled for statuses with no rows)."""
    counts = {status: 0 for status in STATUSES}
    with conn.cursor() as cur:
        cur.execute("SELECT status, COUNT(*) FROM reel_jobs GROUP BY status")
        for status, count in cur.fetchall():
            counts[status] = int(count)
    return counts


def get_recent_failures(conn, limit: int = 10) -> list:
    """Most recent failed jobs, newest first."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, saved_post_pk, attempts, last_error, updated_at"
            " FROM reel_jobs WHERE status = 'failed'"
            " ORDER BY updated_at DESC LIMIT %s",
            (limit,),
        )
        return cur.fetchall()


def get_oldest_pending(conn):
    """Oldest still-pending job, or None when the queue is drained."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, saved_post_pk, created_at"
            " FROM reel_jobs WHERE status = 'pending'"
            " ORDER BY created_at LIMIT 1"
        )
        return cur.fetchone()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Report reel video job queue status"
    )
    parser.add_argument(
        "--failures",
        type=int,
        default=10,
        help="How many recent failed jobs to list (default 10).",
    )
    args = parser.parse_args()

    conn = get_conn()
    try:
        counts = get_status_counts(conn)
        total = sum(counts.values())
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S %Z")
        print(f"Reel job queue status at {now}")
        print(f"  total:      {total}")
        for status in STATUSES:
            print(f"  {status + ':':<12}{counts[status]}")

        oldest = get_oldest_pending(conn)
        if oldest:
            job_id, post_pk, created_at = oldest
            print(
                f"\nOldest pending: job {job_id} (post {post_pk},"
                f" enqueued {created_at})"
            )
        else:
            print("\nQueue drained: nothing pending.")

        failures = get_recent_failures(conn, limit=args.failures)
        if failures:
            print(f"\nRecent failures ({len(failures)}):")
            for job_id, post_pk, attempts, error, updated_at in failures:
                err = (error or "").strip().splitlines()
                err = err[0][:160] if err else "(no error recorded)"
                print(
                    f"  job {job_id} post {post_pk}"
                    f" attempts={attempts} at {updated_at}: {err}"
                )
        elif counts["failed"]:
            print("\nNo failures to list.")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
