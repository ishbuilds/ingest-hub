# ingest-hub

ingest-hub captures links you send it and stores them in your Second Brain database. You send an Instagram, X, or Threads link over Telegram, the HTTP API, or the CLI. The service fetches the content, files it into a collection, archives its media to S3-compatible storage, and embeds it for semantic search. The sibling my-brain-hub app reads the same database and provides search, chat, and organization.

## Sources

- Instagram posts, reels, and carousels. Public lookup first, your login session only as fallback.
- X posts and threads. Fetched through the vendored xthread2md provider.
- Threads posts. Same provider, Threads path.

## How a link becomes a record

1. You send a URL to the Telegram bot, the HTTP API, or the CLI.
2. The service parses and normalizes the URL.
3. It fetches the post through the source provider.
4. It upserts the post and its resources into Postgres. Repeats are safe; the same post never creates a duplicate row.
5. It files the post into a collection. You can name one, or the LangGraph agent picks one. If the agent fails, the post lands in Inbox.
6. It embeds the text into the shared post_chunks table when embeddings are configured. Embedding failures never fail the ingest.
7. Media workers archive thumbnails and images to S3-compatible storage. Reel videos go through a durable queue.

## Entry points

- `capture.py`: Telegram polling plus the HTTP API in one process.
- `ingest.py`: CLI for Instagram links.
- `media_worker.py`: thumbnail backfill for Instagram posts.
- `ingest_hub.media.reel_worker`: drains the reel_jobs queue and archives reel videos. Also runs as the `reel-worker` compose service.
- `backfill_reels.py`: enqueue video archival for older reels.
- `backfill_social_media.py`: enqueue image archival for older X/Threads rows.
- `reindex.py`: embed pending rows or rebuild the full vector index.
- `evals/`: smoke checks that need live services. Not unit tests.

## Setup

You need Python 3.13, `uv`, and a Postgres database. S3-compatible storage and model providers are optional.

1. Copy the example env file and fill in your values:

```sh
cp .env.example .env
```

2. Create the schema, then apply migrations in order:

```sh
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f schema.sql
for f in migrations/*.sql; do psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f "$f"; done
```

There is no migration ledger. Inspect the target database before you apply anything to production.

3. Install and test:

```sh
uv sync --frozen
uv run python -m unittest discover -s tests -v
```

## Configuration

All settings come from the environment. The groups that matter:

- Database: `DATABASE_URL`, `DB_SSLMODE`.
- Capture: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_CHAT_ID` (one ID or a comma-separated list), `INGEST_TOKEN`, `CAPTURE_HOST`, `CAPTURE_PORT`.
- Instagram fallback login: `INSTAGRAM_SESSION_ID`. Public lookup runs first; the session is used only when public lookup fails.
- Classification: `LLM_PROVIDER` (`ollama`, `azure`, or `openai`) plus the matching provider variables.
- Embeddings: `EMBEDDING_PROVIDER`, `EMBEDDING_MODEL`, `EMBEDDING_API_KEY`, `EMBEDDING_DIMENSIONS`. Your model must emit 1536-dimension vectors to match the `post_chunks.embedding` column. If you switch models, run `reindex.py` for a full rebuild.
- Storage: `MINIO_ENDPOINT`, `MINIO_ACCESS_KEY`, `MINIO_SECRET_KEY`, `MINIO_BUCKET`, `MINIO_SECURE`. The names say MinIO; any S3-compatible endpoint works.
- Reel worker: `REEL_WORKER_THREADS` (default 4), `REEL_MAX_VIDEO_BYTES` (default 300 MB), `REEL_MAX_ATTEMPTS` (default 5), `REEL_WORKER_POLL_SECONDS` (default 30).

Never commit `.env`. Never print secrets in logs.

## Run

- `uv run capture.py`: start the Telegram bot and HTTP API.
- `uv run capture.py --dry-run`: simulate an ingest. It still contacts source and model services.
- `uv run ingest.py --url "https://www.instagram.com/reel/.../" --collection "Fitness"`: ingest one Instagram link.
- `uv run media_worker.py --failed-only`: retry Instagram thumbnails that failed.
- `uv run -m ingest_hub.media.reel_worker`: drain the reel video queue.
- `uv run backfill_reels.py --dry-run`: list older reels missing archived video.
- `uv run backfill_social_media.py --dry-run`: list older social rows missing archived images.
- `uv run reindex.py --pending-only`: embed rows that missed embedding.

## HTTP API

`GET /v1/healthz` is public. Every other route needs `Authorization: Bearer <INGEST_TOKEN>`.

- `GET /v1/healthz`: process liveness. It does not probe dependencies.
- `GET /v1/collections`: list collections.
- `POST /v1/collections`: create a collection.
- `POST /v1/ingest`: ingest an Instagram or X/Threads URL.

## Media archival

- Instagram thumbnails: the media worker downloads them and records storage keys on the post.
- X/Threads images: the social worker uploads them to storage and records keys per image.
- Reel videos: each new reel enqueues a `reel_jobs` row. The reel worker claims rows with `SELECT ... FOR UPDATE SKIP LOCKED`, downloads the MP4 (refreshing expired CDN URLs through your Instagram session when needed), uploads it to `posts/{pk}/video.mp4`, and marks the job done. Videos larger than 300 MB are skipped. Failed jobs retry up to 5 times.
- Videos on X/Threads posts are not downloaded. The database keeps the source CDN URL.

## Search and classification

- The LangGraph agent in `ingest_hub/agent/` files Instagram saves into collections. It runs only when you do not name a collection.
- `ingest_hub/rag/` chunks post text and writes vectors to the `post_chunks` table with pgvector.
- my-brain-hub reads `post_chunks` for semantic chat over your archive.

## Limits

- Direct `x.com/i/article/...` links are rejected. Send the carrying status post URL instead.
- An X "thread" here means the linked post plus its same-author ancestors. A reply from another author stops the walk. You cannot discover later replies from a root URL with this provider.
- Social fetching depends on public provider responses. Providers change their formats; fetching can break without warning.
- Migration `007` created `web_clips` tables, but the pipeline no longer writes web clips. The tables stay for existing rows.

## Tests

Run the hermetic suite:

```sh
uv run python -m unittest discover -s tests -v
```

On 2026-09-30 this gave 91 passed and 1 skipped. The suite covers Instagram fallback, social ingest, media workers, the reel queue, RAG helpers, and capture paths. It does not touch live Instagram, X, Telegram, databases, storage, or models. The scripts in `evals/` need real services and real credentials.
