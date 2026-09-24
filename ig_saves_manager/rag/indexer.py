"""Index saved_posts + social_posts content into post_chunks (embeddings).

Called from the ingestion path right after an upsert (so new content is
retrievable immediately) and from a pending sweep for backfill / retries.
"""
from __future__ import annotations

from psycopg.types.json import Jsonb

from ig_saves_manager.rag.chunking import chunk_text
from ig_saves_manager.rag.embeddings import embed_texts, is_configured


def _vec_literal(vec: list[float]) -> str:
    """pgvector accepts a textual ``[a,b,c]`` literal cast to ::vector."""
    return "[" + ",".join(repr(float(x)) for x in vec) + "]"


def _upsert_chunks(conn, *, source_table, source_ref, source_url, chunks, metas, vectors):
    """Replace a source's chunks atomically, then insert the new ones."""
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM post_chunks WHERE source_table=%s AND source_ref=%s",
            (source_table, source_ref),
        )
        for position, (content, meta, vec) in enumerate(zip(chunks, metas, vectors)):
            cur.execute(
                """
                INSERT INTO post_chunks
                    (source_table, source_ref, source_url, position, content, meta, embedding)
                VALUES (%s, %s, %s, %s, %s, %s, %s::vector)
                """,
                (
                    source_table,
                    source_ref,
                    source_url,
                    position,
                    content,
                    Jsonb(meta),
                    _vec_literal(vec),
                ),
            )


def index_social_post(conn, platform: str, post_id: str) -> int:
    """Chunk + embed one social_posts row. Returns the number of chunks stored."""
    if not is_configured():
        return 0
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT post_url, author_handle, author_name, platform, created_at, text, markdown_doc
            FROM social_posts
            WHERE platform=%s AND post_id=%s
            """,
            (platform, post_id),
        )
        row = cur.fetchone()
    if not row:
        return 0
    post_url, handle, name, plat, created_at, text, md_doc = row
    # Prefer the post's own markdown text; fall back to the rendered thread doc.
    content = (text or "").strip() or (md_doc or "").strip()
    chunks = chunk_text(content)
    if not chunks:
        _mark_social_embedded(conn, platform, post_id)
        return 0
    vectors = embed_texts(chunks)
    if len(vectors) != len(chunks):
        raise RuntimeError("embedding count mismatch")
    meta = {
        "author_handle": handle,
        "author_name": name,
        "platform": plat,
        "created_at": created_at.isoformat() if created_at else None,
    }
    _upsert_chunks(
        conn,
        source_table="social_posts",
        source_ref=f"{platform}:{post_id}",
        source_url=post_url,
        chunks=chunks,
        metas=[meta for _ in chunks],
        vectors=vectors,
    )
    _mark_social_embedded(conn, platform, post_id)
    return len(chunks)


def _mark_social_embedded(conn, platform, post_id) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE social_posts SET embedded_at=now() WHERE platform=%s AND post_id=%s",
            (platform, post_id),
        )


def index_web_clip(conn, clip_id: str) -> int:
    """Chunk + embed one web_clips row. Returns the number of chunks stored."""
    if not is_configured():
        return 0
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT url, title, author, site_name, domain, published_date,
                   content_markdown, language
            FROM web_clips
            WHERE id=%s
            """,
            (clip_id,),
        )
        row = cur.fetchone()
    if not row:
        return 0
    url, title, author, site_name, domain, published_date, content_md, lang = row
    # Prepend the title so the title itself is searchable.
    content = f"# {title}\n\n{(content_md or '').strip()}".strip()
    chunks = chunk_text(content)
    if not chunks:
        _mark_web_clip_embedded(conn, clip_id)
        return 0
    vectors = embed_texts(chunks)
    if len(vectors) != len(chunks):
        raise RuntimeError("embedding count mismatch")
    meta = {
        "title": title,
        "author": author,
        "site_name": site_name,
        "domain": domain,
        "platform": "web",
        "published_date": published_date.isoformat() if published_date else None,
    }
    _upsert_chunks(
        conn,
        source_table="web_clips",
        source_ref=clip_id,
        source_url=url,
        chunks=chunks,
        metas=[meta for _ in chunks],
        vectors=vectors,
    )
    _mark_web_clip_embedded(conn, clip_id)
    return len(chunks)


def _mark_web_clip_embedded(conn, clip_id) -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE web_clips SET embedded_at=now() WHERE id=%s", (clip_id,))


def index_saved_post(conn, pk: int) -> int:
    """Chunk + embed one saved_posts row (caption + transcript). Returns chunk count."""
    if not is_configured():
        return 0
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT pk, code, ig_url, author_username, media_type, caption, transcript
            FROM saved_posts
            WHERE pk=%s
            """,
            (pk,),
        )
        row = cur.fetchone()
    if not row:
        return 0
    pk, code, ig_url, author_username, media_type, caption, transcript = row
    parts = [p for p in (caption or "", transcript or "") if p and p.strip()]
    content = "\n\n".join(p.strip() for p in parts)
    chunks = chunk_text(content)
    if not chunks:
        _mark_saved_embedded(conn, pk)
        return 0
    vectors = embed_texts(chunks)
    if len(vectors) != len(chunks):
        raise RuntimeError("embedding count mismatch")
    meta = {
        "author_username": author_username,
        "media_type": media_type,
        "code": code,
    }
    _upsert_chunks(
        conn,
        source_table="saved_posts",
        source_ref=str(pk),
        source_url=ig_url,
        chunks=chunks,
        metas=[meta for _ in chunks],
        vectors=vectors,
    )
    _mark_saved_embedded(conn, pk)
    return len(chunks)


def _mark_saved_embedded(conn, pk) -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE saved_posts SET embedded_at=now() WHERE pk=%s", (pk,))


def index_pending(conn, limit: int = 50) -> dict:
    """Embed social + saved + web_clip rows that have no chunks yet. Returns a summary."""
    if not is_configured():
        return {"social": 0, "saved": 0, "web": 0, "skipped": "embeddings not configured"}

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT platform, post_id FROM social_posts
            WHERE embedded_at IS NULL
            ORDER BY first_seen_at ASC
            LIMIT %s
            """,
            (limit,),
        )
        social_rows = cur.fetchall()
        cur.execute(
            """
            SELECT pk FROM saved_posts
            WHERE embedded_at IS NULL
              AND (COALESCE(caption, '') <> '' OR COALESCE(transcript, '') <> '')
            ORDER BY first_seen_at ASC
            LIMIT %s
            """,
            (limit,),
        )
        saved_rows = cur.fetchall()
        cur.execute(
            """
            SELECT id FROM web_clips
            WHERE embedded_at IS NULL
              AND COALESCE(content_markdown, '') <> ''
            ORDER BY clipped_at ASC
            LIMIT %s
            """,
            (limit,),
        )
        web_rows = cur.fetchall()

    social_ok = 0
    for platform, post_id in social_rows:
        try:
            index_social_post(conn, platform, post_id)
            social_ok += 1
        except Exception as exc:  # noqa: BLE001
            print(f"[rag] index social_posts {platform}:{post_id} failed: {exc}", flush=True)

    saved_ok = 0
    for (pk,) in saved_rows:
        try:
            index_saved_post(conn, pk)
            saved_ok += 1
        except Exception as exc:  # noqa: BLE001
            print(f"[rag] index saved_posts pk={pk} failed: {exc}", flush=True)

    web_ok = 0
    for (clip_id,) in web_rows:
        try:
            index_web_clip(conn, clip_id)
            web_ok += 1
        except Exception as exc:  # noqa: BLE001
            print(f"[rag] index web_clips id={clip_id} failed: {exc}", flush=True)

    conn.commit()
    return {"social": social_ok, "saved": saved_ok, "web": web_ok}


def reindex_all(conn, *, batch_limit: int = 100) -> dict:
    """Re-embed the entire archive with the currently configured model.

    Use this after switching embedding model/provider so every chunk is in the
    new model's space. It invalidates `embedded_at` on both tables, drops all
    existing chunks, then runs the pending sweep in batches until nothing is
    left. Safe to re-run / resume — already-embedded rows are skipped.

    For a model with a DIFFERENT dimension, run the column-dimension migration
    (ALTER post_chunks.embedding) BEFORE calling this, and set
    EMBEDDING_DIMENSIONS to match.
    """
    if not is_configured():
        return {"social": 0, "saved": 0, "skipped": "embeddings not configured"}

    with conn.cursor() as cur:
        cur.execute("UPDATE social_posts SET embedded_at = NULL")
        cur.execute("UPDATE saved_posts SET embedded_at = NULL")
        cur.execute("UPDATE web_clips SET embedded_at = NULL")
        cur.execute("TRUNCATE post_chunks")
    conn.commit()

    total = {"social": 0, "saved": 0, "web": 0}
    while True:
        batch = index_pending(conn, limit=batch_limit)
        if batch.get("skipped"):
            return {**total, "skipped": batch["skipped"]}
        if batch["social"] == 0 and batch["saved"] == 0 and batch["web"] == 0:
            break
        total["social"] += batch["social"]
        total["saved"] += batch["saved"]
        total["web"] += batch["web"]
    return total
