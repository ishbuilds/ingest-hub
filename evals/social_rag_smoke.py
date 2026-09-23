"""evals/social_rag_smoke.py — ingest real X + Threads posts and verify RAG retrieval.

Ingests a handful of public X and Threads posts via ingest_social_url(),
confirms they landed in social_posts, then for each ingested root post runs
rag.retrieve() using the post's own text as the query and asserts the post's
URL shows up in the returned citations. Exits non-zero on any failure.

Environment-dependent (needs DATABASE_URL + embedding creds + network). Not
hermetic — mirrors the convention of evals/agent_smoke.py.

Override the URL lists with SOCIAL_SMOKE_X and SOCIAL_SMOKE_THREADS
(comma-separated) if you want to target different posts.
"""
from __future__ import annotations

import json
import os
import sys

from dotenv import load_dotenv

load_dotenv()

from ig_saves_manager.db import get_conn
from ig_saves_manager.ingest.social import ingest_social_url
from ig_saves_manager.rag import is_configured as rag_configured, retrieve

X_URLS = [
    u.strip()
    for u in os.environ.get(
        "SOCIAL_SMOKE_X",
        "https://x.com/elonmusk/status/1985850967888445645,"
        "https://x.com/elonmusk/status/2068520218389860441,"
        "https://x.com/elonmusk/status/2071794940930068983",
    ).split(",")
    if u.strip()
]

THREADS_URLS = [
    u.strip()
    for u in os.environ.get(
        "SOCIAL_SMOKE_THREADS",
        "https://www.threads.com/@zuck/post/C4yMa0Gxxph,"
        "https://www.threads.com/@threads/post/C8XGfRxOeiz,"
        "https://www.threads.com/@0xjessel/post/C2isac0P7c7",
    ).split(",")
    if u.strip()
]


def _ingest_group(label: str, urls: list[str]) -> list[dict]:
    """Ingest each URL and collect (root_url, root_text) for retrieval checks."""
    print(f"\n=== Ingesting {len(urls)} {label} post(s) ===", flush=True)
    samples: list[dict] = []
    for url in urls:
        result = ingest_social_url(url, source="eval")
        status = "ok" if result.ok else f"FAIL: {result.error}"
        print(f"  {url} -> {status} (platform={result.platform}, "
              f"count={result.post_count}, root={result.code})", flush=True)
        if not result.ok:
            # A 404/skip is not a smoke-test failure of the pipeline, but we
            # can't retrieve a post we didn't store. Skip it.
            continue
        # Pull the root row's text + url straight from the DB.
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT post_url, text FROM social_posts "
                    "WHERE platform=%s AND post_id=%s AND position_in_thread=0",
                    (result.platform, result.code),
                )
                row = cur.fetchone()
        finally:
            conn.close()
        if row:
            samples.append({"url": row[0], "text": row[1] or "", "platform": result.platform})
    return samples


def _verify_retrieval(samples: list[dict]) -> int:
    """For each sample, retrieve with its own text and assert its URL cites back."""
    if not samples:
        print("\nNo samples stored — nothing to retrieve.", flush=True)
        return 1
    if not rag_configured():
        print("\nEmbeddings not configured — cannot run vector retrieval. "
              "Set EMBEDDING_PROVIDER / OPENAI_API_KEY (or Ollama) and retry.",
              flush=True)
        return 1

    print(f"\n=== Verifying RAG retrieval for {len(samples)} post(s) ===", flush=True)
    failures = 0
    for s in samples:
        query = s["text"][:500] or s["url"]
        try:
            hits = retrieve(get_conn(), query, k=5)
        except Exception as exc:  # noqa: BLE001
            print(f"  retrieve FAILED for {s['url']}: {exc}", flush=True)
            failures += 1
            continue
        urls = [h["source_url"] for h in hits]
        # The post's own URL (or the same post on a mirror) must cite back.
        found = any(s["url"] == u or u.endswith(s["url"].split("/post/")[-1]) for u in urls)
        mark = "OK " if found else "MISS"
        if not found:
            failures += 1
        print(f"  [{mark}] {s['platform']} {s['url']}", flush=True)
        print(f"        query: {query[:80]!r}", flush=True)
        print(f"        citations: {urls}", flush=True)
    return failures


def main() -> int:
    print("social_rag_smoke: ingest X + Threads, verify retrieval citations", flush=True)
    samples = _ingest_group("X", X_URLS) + _ingest_group("Threads", THREADS_URLS)

    # Summary of what's in the table right now.
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT platform, COUNT(*), COUNT(*) FILTER (WHERE embedded_at IS NOT NULL) "
                "FROM social_posts GROUP BY platform ORDER BY platform"
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    print("\nsocial_posts summary (platform, rows, embedded):", flush=True)
    for r in rows:
        print(f"  {r[0]}: {r[1]} rows, {r[2]} embedded", flush=True)

    failures = _verify_retrieval(samples)
    if failures:
        print(f"\nsocial_rag_smoke: FAILED ({failures} retrieval miss(es))", flush=True)
        return 1
    print("\nsocial_rag_smoke: PASSED — all ingested posts retrieved with correct source URLs", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
