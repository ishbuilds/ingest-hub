"""ingest_jobs CRUD helpers."""
from __future__ import annotations

from ig_saves_manager.db import get_conn


def insert_pending(conn, *, url, normalized_url, collection_id, source,
                   telegram_chat_id, telegram_message_id):
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO ingest_jobs (url, normalized_url, collection_id, source, status,
                                     telegram_chat_id, telegram_message_id)
            VALUES (%s, %s, %s, %s, 'pending', %s, %s)
            RETURNING id
            """,
            (url, normalized_url, collection_id, source, telegram_chat_id, telegram_message_id),
        )
        return str(cur.fetchone()[0])


def reset_for_retry(conn, job_id):
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE ingest_jobs
            SET status='pending', error=NULL, result_pk=NULL, processed_at=NULL
            WHERE id=%s
            """,
            (job_id,),
        )


def insert_failed(conn, *, url, normalized_url, source, error,
                  telegram_chat_id, telegram_message_id):
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO ingest_jobs (url, normalized_url, source, status, error,
                                     telegram_chat_id, telegram_message_id)
            VALUES (%s, %s, %s, 'failed', %s, %s, %s)
            RETURNING id
            """,
            (url, normalized_url, source, error, telegram_chat_id, telegram_message_id),
        )
        return str(cur.fetchone()[0])


def mark(conn, job_id, *, status, result_pk=None, error=None):
    with conn.cursor() as cur:
        if status == "done":
            cur.execute(
                "UPDATE ingest_jobs SET status='done', result_pk=%s, processed_at=now() "
                "WHERE id=%s",
                (result_pk, job_id),
            )
        else:
            cur.execute(
                "UPDATE ingest_jobs SET status='failed', error=%s, processed_at=now() "
                "WHERE id=%s",
                (error, job_id),
            )


def set_collection(conn, job_id, collection_id):
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE ingest_jobs SET collection_id=%s WHERE id=%s",
            (collection_id, job_id),
        )


def list_failed(conn, limit: int) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, url, normalized_url, collection_id, source,
                   telegram_chat_id, telegram_message_id
            FROM ingest_jobs
            WHERE status='failed'
            ORDER BY created_at ASC
            LIMIT %s
            """,
            (limit,),
        )
        rows = cur.fetchall()

    jobs = []
    for row in rows:
        jobs.append(
            {
                "id": str(row[0]),
                "url": row[1],
                "normalized_url": row[2],
                "collection_id": str(row[3]) if row[3] else None,
                "source": row[4],
                "telegram_chat_id": row[5],
                "telegram_message_id": row[6],
            }
        )
    return jobs
