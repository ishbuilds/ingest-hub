# ig-saves-manager

Capture and ingestion service for a personal Second Brain archive. Telegram
accepts every supported source, the authenticated HTTP API accepts Instagram
and X/Threads links, and the CLI ingests Instagram links. Normalized content is
stored in Supabase Postgres for the sibling MyBrainHub application.

## Supported sources

| Source | Fetch path | Stored as |
| --- | --- | --- |
| Instagram posts, reels, carousels | `instagrapi`, public GraphQL first and authenticated fallback | `saved_posts`, `saved_post_resources` |
| X posts, threads, and linked long-form articles | vendored `xthread2md` with FxTwitter | `social_posts` (one row per thread part) |
| Threads posts | vendored `xthread2md` Threads provider | `social_posts` |
| Generic web articles | `curl-cffi` + Trafilatura + html2text | `web_clips` |

All three content families can be embedded into the shared `post_chunks` table.
Instagram saves use `saved_post_collections`; X/Threads and web clips use their
own junction tables against the same `collections` taxonomy.

## Runtime shape

```text
Telegram / HTTP / CLI
        |
        v
capture + ingest dispatch
  | Instagram -> instagrapi
  | X/Threads -> xthread2md providers
  | Web        -> Trafilatura extraction
        |
        +------> Supabase Postgres
        |          posts, clips, resources, collections,
        |          ingest_jobs, post_chunks
        |
        +------> embedding provider (optional, non-fatal)
        |
        +------> S3-compatible object storage (best-effort media workers)
```

`capture.py` runs Telegram polling and Starlette in one async process. Instagram
and social media tasks can launch background media persistence after ingest.
Those tasks are not durable; `media_worker.py` and the social-media worker are
the recovery/backfill paths.

## Install and configure

Requirements: Python 3.13, `uv`, PostgreSQL access, and optional S3-compatible
storage and model providers.

```powershell
uv sync --frozen
Copy-Item .env.example .env
```

Important environment groups are documented in `.env.example`:

- `DATABASE_URL` for the shared Supabase/Postgres database.
- `INSTAGRAM_SESSION_ID` for lazy fallback when public lookup cannot read a
  post.
- Telegram and HTTP capture credentials (`TELEGRAM_*`, `INGEST_TOKEN`).
- Chat/classification provider settings (`LLM_PROVIDER`, OpenAI/Azure/Ollama
  variables).
- Embedding settings (`EMBEDDING_*`). The configured dimension must match the
  `post_chunks.embedding` vector dimension.
- S3-compatible storage settings (`MINIO_*`) and media throttling.

Never commit `.env` or print its values in logs or documentation.

## Database bootstrap

For a new development database, apply the base schema and migrations in order:

```powershell
psql $env:DATABASE_URL -v ON_ERROR_STOP=1 -f schema.sql
Get-ChildItem migrations/*.sql | Sort-Object Name | ForEach-Object {
  psql $env:DATABASE_URL -v ON_ERROR_STOP=1 -f $_.FullName
}
```

Notes:

- `schema.sql` contains the original Instagram/collection tables but does not
  replace the numbered migration sequence.
- Migration `002_storage_keys.sql` uses the session setting
  `app.minio_bucket` for legacy-key backfill. Set it deliberately before that
  migration if legacy rows exist.
- Migration `005` enables pgvector and creates `social_posts` and
  `post_chunks`; `006` adds social collection membership; `007` adds web clips.
- There is no migration ledger. Inspect the target schema before production
  migration or repair work.

## Run

```powershell
# Telegram bot + HTTP API
uv run capture.py

# Safe request simulation (still contacts configured source/model services)
uv run capture.py --dry-run

# Direct Instagram ingest
uv run ingest.py --url "https://www.instagram.com/reel/.../" --collection "Fitness"

# Process Instagram media
uv run media_worker.py --failed-only

# Backfill pending embeddings or rebuild the complete vector index
uv run reindex.py
uv run reindex.py --pending-only
```

The Docker image runs the capture service. `docker-compose.yml` does not
provision Supabase/Postgres, object storage, Telegram, or a model service.

## Capture API

`GET /v1/healthz` is a public liveness check. Other routes require
`Authorization: Bearer <INGEST_TOKEN>`.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/v1/healthz` | Process liveness only; it does not probe dependencies. |
| GET | `/v1/collections` | List collections. |
| POST | `/v1/collections` | Create a collection. |
| POST | `/v1/ingest` | Dispatch an Instagram or X/Threads URL. |

Instagram requests may include `collection_id`, `collection_name`,
`create_collection`, and `dry_run`. With no explicit collection, the LangGraph
agent selects or creates a topic collection and falls back to Inbox on failure.
X/Threads capture stores content for later organization in MyBrainHub. Generic
web clipping currently exists only in the Telegram flow and direct Python API,
not `/v1/ingest`.

## Retrieval and AI

- The LangGraph agent in `ig_saves_manager/agent/` classifies Instagram saves
  against existing collections.
- `ig_saves_manager/rag/` chunks content and writes provider-generated vectors
  to pgvector.
- New ingests attempt inline indexing only when embeddings are configured.
  Failures leave `embedded_at` null and do not fail ingestion.
- `reindex.py` handles pending rows and full-model rebuilds.
- MyBrainHub queries the same `post_chunks` table for semantic chat and falls
  back to Instagram keyword search when vector retrieval returns no hits.

## Media ownership

The Instagram worker downloads thumbnails, writes stable storage keys, and
stores video placeholder JSON rather than full videos. The social worker uploads
images while leaving video URLs external. Storage uses a MinIO-compatible API;
the current consumer may use Storj or another S3-compatible provider.

## Verification

```powershell
uv run python -m unittest discover -s tests -v
```

The smoke programs under `evals/` require a real database and provider access.
They are operator-run evaluations, not hermetic CI tests.

As of 2026-09-23, the unit suite was not fully reproduced in this workspace:
`uv` could not fetch a missing dependency because of a local TLS certificate
chain error, and the system Python lacked project dependencies. No passing
claim should be inferred from that environment failure.

See `TAKEOVER.md` for current risks, ownership boundaries, and open questions.
