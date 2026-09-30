# Agent guide for `ingest-hub`

Read this file first, then `README.md` and `TAKEOVER.md`. This repository owns
capture and ingestion for the shared Second Brain database; the sibling
`my-brain-hub` repository owns the authenticated browser/API experience.

## Current responsibilities

- Accept supported links through Telegram and the HTTP API; the CLI is
  Instagram-specific.
- Ingest Instagram posts/reels/carousels, X and Threads posts/threads.
- Write source records, ingest audit rows, initial collection assignments, and
  shared pgvector chunks to Supabase Postgres.
- Persist Instagram thumbnails and X/Threads images to S3-compatible storage.
- Classify Instagram saves with the LangGraph collection agent when no explicit
  collection is supplied.
- Backfill/rebuild embeddings with `reindex.py`.

## Non-negotiable rules

- Treat `saved_posts.pk` and `(social_posts.platform, social_posts.post_id)`
  as stable source identities. Preserve idempotent upserts.
- Apply SQL files in migration-number order. The repository has no migration
  ledger, so confirm applied schema by introspection before production changes.
- Keep Instagram lookup public-first with lazy authenticated fallback.
- Keep explicit collection choices deterministic. LLM failure must not abort a
  successful Instagram metadata ingest; use the Inbox fallback.
- Keep embedding failures non-fatal. Rows with `embedded_at IS NULL` are the
  retry/backfill contract.
- Do not mix live and dry-run agent requests concurrently: dry-run state is
  process-global in `agent/tools.py`.
- Object-storage work is best-effort and in-process after capture. The batch
  workers are the recovery path. Reel videos additionally use the durable
  `reel_jobs` queue (migration 008): enqueuers insert `pending` rows and the
  `reel-worker` service claims them with `SELECT ... FOR UPDATE SKIP LOCKED`.
- Never commit `.env`, credentials, session cookies, tokens, private archive
  data, or provider responses containing sensitive data.
- Add focused tests for behavior changes. Do not run live Instagram, Telegram,
  database, storage, or model evaluations without confirming the target.

## Source map

- `ingest_hub/ingest/` — Instagram and social ingest flows plus job
  bookkeeping.
- `ingest_hub/capture/` — Telegram polling, Starlette API, progress, and
  background media triggers.
- `ingest_hub/agent/` — LangGraph collection classifier and tools.
- `ingest_hub/media/` — Instagram and social-media download workers plus
  S3-compatible storage helpers.
- `ingest_hub/rag/` — chunking, provider-switched embeddings, indexing,
  and vector retrieval.
- `xthread2md/` — vendored X/Threads fetch, normalization, and Markdown
  rendering.
- `migrations/` — additive schema changes shared with MyBrainHub.
- `tests/` — hermetic unit/regression coverage; `evals/` requires configured
  external services and is not a unit-test suite.

## Safe local checks

```powershell
uv sync --frozen
uv run python -m unittest discover -s tests -v
```

Use `uv run capture.py --dry-run` only when external provider access is
intended. `evals/agent_smoke.py` and `evals/social_rag_smoke.py` contact a real
database and model/provider.

## Deliberately unsupported

- Generic webpage/article ingestion was removed. Migration `007` remains for
  compatibility with existing MyBrainHub web-clip rows and possible future
  restoration, but this service does not create or index new `web_clips`.
- Direct `x.com/i/article/...` links are rejected. Submit the carrying
  `x.com/<user>/status/<id>` post instead; only content returned by the social
  provider is stored.
- X thread reconstruction follows the linked post's `replying_to` parent chain
  and includes only same-author ancestors (case-insensitive match). A
  cross-author parent stops the walk. Forward discovery (replies below the
  linked post) is not possible with this unauthenticated provider; link a
  later reply to reconstruct earlier same-author parts.
