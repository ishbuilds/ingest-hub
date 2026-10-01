# Agent guide for ingest-hub

This repo owns capture and ingestion for the shared Second Brain database. The sibling my-brain-hub repo owns the web app and API. Read this file, then README.md.

## What this repo does

- Accept Instagram, X, and Threads links through Telegram, the HTTP API, and the CLI.
- Upsert posts, resources, collections, ingest audit rows, and pgvector chunks into Postgres.
- Archive Instagram thumbnails and X/Threads images to S3-compatible storage.
- Archive reel videos through the durable `reel_jobs` queue.
- Classify Instagram saves with the LangGraph agent when no collection is named.
- Backfill and rebuild embeddings with `reindex.py`.

## Rules

- Treat `saved_posts.pk` and `(social_posts.platform, social_posts.post_id)` as stable identities. Keep upserts idempotent.
- Apply migrations in number order. There is no ledger, so introspect the target schema before production changes.
- Instagram lookup stays public-first. Use the authenticated session only as fallback.
- A failed classification must never fail a good ingest. Fall back to Inbox.
- Embedding failures are non-fatal. Rows with `embedded_at IS NULL` are the retry contract.
- Do not run live and dry-run agent requests at the same time. Dry-run state is process-global in `agent/tools.py`.
- Reel queue: enqueuers insert pending rows, the reel-worker claims them with `SELECT ... FOR UPDATE SKIP LOCKED`.
- Media work after capture is best-effort and in-process. The batch workers are the recovery path.
- Never commit `.env`, credentials, session cookies, tokens, or private archive data.
- Keep `CHANGELOG.md` current: every change pushed to `main` adds an entry
  under `[Unreleased]` (Added / Changed / Fixed / Removed, with the commit
  reference); move the section to a dated heading when cutting a release.
- Add focused tests for behavior changes. Do not run live provider, database, storage, or model checks without confirming the target first.

## Source map

- `ingest_hub/ingest/`: Instagram and social ingest flows, job bookkeeping.
- `ingest_hub/capture/`: Telegram polling, HTTP API, progress, media triggers.
- `ingest_hub/agent/`: LangGraph collection classifier.
- `ingest_hub/media/`: download workers and S3-compatible storage helpers.
- `ingest_hub/rag/`: chunking, embeddings, indexing, retrieval.
- `xthread2md/`: vendored X/Threads fetch and Markdown rendering.
- `migrations/`: additive schema changes shared with my-brain-hub.
- `tests/`: hermetic unit and regression tests. `evals/` needs live services.

## Safe local checks

```sh
uv sync --frozen
uv run python -m unittest discover -s tests -v
```

Use `uv run capture.py --dry-run` only when you intend to contact live providers.

## Deliberately unsupported

- Generic webpage ingestion. Migration `007` tables remain for old rows, but the pipeline writes no new web clips.
- Direct `x.com/i/article/...` links. Send the carrying status post URL.
- X thread reconstruction follows same-author reply parents only. Later replies are not discoverable from a root URL.
