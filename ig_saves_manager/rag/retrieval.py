"""Vector similarity retrieval over post_chunks.

One cosine-similarity query serves both saved_posts (reels) and
social_posts (X / Threads) chunks. Each hit carries its original post
URL so chat citations can link back to the source.
"""
from __future__ import annotations

from typing import Any

from ig_saves_manager.rag.embeddings import embed_query, is_configured


def retrieve(conn, query: str, *, k: int = 8) -> list[dict[str, Any]]:
    """Return the top-k chunks most similar to ``query``.

    Each result dict: {source_table, source_ref, source_url, content,
    meta, score}. Raises RuntimeError if embeddings are not configured.
    """
    if not is_configured():
        raise RuntimeError("Embeddings not configured — cannot run vector retrieval.")
    if not (query or "").strip():
        return []
    qvec = embed_query(query)
    literal = "[" + ",".join(repr(float(x)) for x in qvec) + "]"
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT source_table, source_ref, source_url, content, meta,
                   1 - (embedding <=> %s::vector) AS score
            FROM post_chunks
            WHERE embedding IS NOT NULL
            ORDER BY embedding <=> %s::vector
            LIMIT %s
            """,
            (literal, literal, k),
        )
        rows = cur.fetchall()
    return [
        {
            "source_table": r[0],
            "source_ref": r[1],
            "source_url": r[2],
            "content": r[3],
            "meta": r[4],
            "score": float(r[5]) if r[5] is not None else 0.0,
        }
        for r in rows
    ]
