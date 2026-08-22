# ig-saves-manager

I save a lot of Instagram posts. Workouts, recipes, AI tutorials, random things I want to come back to. The problem is Instagram's saved collection is a black hole. You save something, forget about it, and never see it again.

This project fixes that. It pulls everything you've saved from Instagram into a Supabase database, so you own the data. The long-term goal is to connect it to a LangGraph agent that can answer questions like "what did I save about cable exercises last month?" It's a second brain built on content you already curated.

## What it does

- Fetches your Instagram saved posts using the private Instagram API, via instagrapi.
- Stores each post as a structured row in Supabase PostgreSQL. Media type, caption, author, video URL, raw JSON dump, everything.
- Handles all media types: reels, photos, and carousels. Carousel slides go into a child table.
- Deduplicates intelligently. Incremental syncs only insert posts you haven't seen before.
- Logs every sync run, so you can audit what changed and when.

## Stack

| Layer | Tool |
|---|---|
| Data ingestion | Python and instagrapi |
| Database | Supabase, PostgreSQL and JSONB |
| Package manager | uv |
| Deployment | Docker and docker-compose |

## Getting started

### 1. Clone and install dependencies

```bash
git clone https://github.com/your-username/ig-saves-manager
cd ig-saves-manager
uv sync
```

### 2. Configure environment

Copy `.env.example` to `.env` and fill in your values.

```bash
cp .env.example .env
```

```ini
# Supabase connection string (Settings, Database, URI)
DATABASE_URL=postgresql://...

# Your Instagram session cookie (grab from browser DevTools, Application, Cookies, sessionid)
INSTAGRAM_SESSION_ID=your_session_id_here
```

### 3. Apply the database schema

Run this once against your Supabase project. Paste it into the SQL Editor, or use psql.

```bash
psql $DATABASE_URL -f schema.sql
```

Or run it via Python.

```bash
uv run python -c "
import psycopg, os
from dotenv import load_dotenv
load_dotenv()
conn = psycopg.connect(os.environ['DATABASE_URL'], sslmode='require')
conn.execute(open('schema.sql').read())
conn.commit()
"
```

## Database schema

Two tables.

saved_posts holds one row per Instagram post, ever. It includes structured columns for author, caption, media type, and timestamps, plus a raw_json JSONB column with the full instagrapi response. Nothing gets thrown away.

saved_post_resources holds child rows for carousel posts. Each slide in a multi-image or multi-video post gets its own row, with its own media URLs.

If you ever need a local JSON export again, reconstruct it directly from the database.

```sql
SELECT COALESCE(jsonb_agg(raw_json ORDER BY first_seen_at), '[]'::jsonb) AS payload
FROM saved_posts;
```

## Running with Docker

```bash
docker-compose up capture
```

The capture process runs `capture.py` and exposes the Telegram bot + HTTP API.

## Capture: Telegram bot + HTTP API

Instead of saving posts into Instagram collections, you can send an Instagram URL directly to the pipeline. The `capture.py` process runs a Telegram bot and a small HTTP API in a single async process.

### Setup

1. Apply the collections migration to your Supabase database:

```bash
psql $DATABASE_URL -f migrations/001_collections.sql
```

This creates `collections`, `saved_post_collections`, and `ingest_jobs` tables, seeds two system collections (`Inbox`, `Instagram Saves`), and backfills all existing `saved_posts` into `Instagram Saves`.

2. Add these to `.env`:

```ini
TELEGRAM_BOT_TOKEN=          # from @BotFather
TELEGRAM_ALLOWED_CHAT_ID=    # your Telegram user ID (DM @userinfobot)
INGEST_TOKEN=               # any random string, used as Bearer token for the HTTP API
CAPTURE_HOST=0.0.0.0
CAPTURE_PORT=8787
```

3. Start the capture process:

```bash
uv run capture.py
# or via Docker:
docker-compose up capture
```

### Telegram usage

- Send a reel/post URL to the bot. It shows a keyboard of your collections — tap one to save.
- Type `Fitness https://instagram.com/reel/...` to save into a collection named Fitness. If it exists, it saves immediately. If not, the bot offers Create or Pick existing.
- Tap **➕ New** on the collection keyboard, then type a name to create a new collection and save into it.
- `/collections` lists all collections with counts.
- `/cancel` aborts any pending save.

### HTTP API

All routes require `Authorization: Bearer <INGEST_TOKEN>`.

| Method | Path | Description |
|---|---|---|
| GET | `/v1/healthz` | Health check (`{"ok": true}`) |
| GET | `/v1/collections` | List all collections |
| POST | `/v1/collections` | Create a collection (`{"name": "Fitness"}`) |
| POST | `/v1/ingest` | Ingest a URL (see below) |

`POST /v1/ingest` body:

```json
{
  "url": "https://www.instagram.com/reel/XXXX/",
  "collection_id": "uuid-or-omit",
  "collection_name": "Fitness-or-omit",
  "create_collection": false
}
```

If both `collection_id` and `collection_name` are sent, `collection_id` wins. If neither is sent, the post is auto-filed by topic via the LLM (see below), falling back to Inbox when the LLM is unavailable or finds no match.

### iOS Shortcut contract

To build a Shortcut that shares an Instagram URL from the Share Sheet:

1. Get contents of `https://<host>:8787/v1/collections` with Bearer token.
2. `Choose from Menu` using `collections[].name`, plus an item `➕ New collection`.
3. If New: `Ask for Input` for the name, then `POST /v1/collections` with `{"name": "..."}`.
4. `POST /v1/ingest` with the shared URL and the selected `collection_id`.
5. Show `Saved to {name}` or the error string.

### CLI

You can also ingest a URL from the command line without the bot or HTTP server:

```bash
uv run ingest.py --url https://www.instagram.com/reel/XXXX/ --collection "Fitness" --create
```

## LLM topic classification

Collections can be filled automatically by an LLM instead of by hand. This is used in two places:

- **Backfill** (`classify_collections.py`): a one-time pass that groups your existing saved posts into topic collections, using only captions already in the DB (no Instagram contact).
- **Live auto-filing** (`ingest.py`): when a URL arrives with no collection specified, the post is classified against your existing collections. If the LLM is unavailable or finds no confident match, it falls back to **Inbox**. Explicit choices (a Telegram button, a `collection_name`, or an API `collection_id`) always skip the LLM.

### Provider setup

Pick one provider in `.env` via `LLM_PROVIDER` (`ollama` | `openai` | `azure`):

```ini
LLM_PROVIDER=ollama
OLLAMA_HOST=http://localhost:11434
OLLAMA_MODEL=llama3.1          # run `ollama pull llama3.1` first

# or OpenAI
OPENAI_API_KEY=
OPENAI_MODEL=gpt-4o-mini

# or Azure OpenAI
AZURE_OPENAI_API_KEY=
AZURE_OPENAI_ENDPOINT=
AZURE_OPENAI_DEPLOYMENT=
AZURE_OPENAI_API_VERSION=2024-08-01-preview
```

Classification is dependency-free (stdlib HTTP) and fails soft: any error routes to Inbox rather than crashing an ingest.

### Backfill: two steps

```bash
# 1. Propose a topic list from a sample of your captions → writes taxonomy.json
uv run classify_collections.py --propose

# 2. Review / edit taxonomy.json, then classify all posts (resumable)
uv run classify_collections.py --run
```

Only posts not already tagged with `source='llm_topic'` are processed on `--run`, so it resumes safely if interrupted. Each post is assigned up to two categories. Your existing "Instagram Saves" membership is left untouched.

### Telegram behavior

- Send a URL with no name → the bot auto-files it and replies with a **Change collection** button to override.
- Tapping **Change collection** shows the picker; choosing one moves the post (removes the auto assignment, adds your choice).

### Dry-run mode

Run capture or ingest with `--dry-run` to fetch from Instagram and run LLM classification **without writing anything to the database**. The exact rows that would be inserted are dumped as JSON to the console.

```bash
# CLI
uv run ingest.py --url https://www.instagram.com/reel/XXXX/ --dry-run

# Capture process (whole session)
uv run capture.py --dry-run
```

In dry-run, Telegram replies are prefixed with `DRY RUN —` and the Change collection button is hidden. The HTTP API accepts `"dry_run": true` per request or inherits the session flag.

## LangGraph agentic classifier

When a Telegram user sends an Instagram URL **without** picking a collection, and when the HTTP `/v1/ingest` endpoint receives a URL with no collection, the request is routed through a small LangGraph `StateGraph` (`agent/` package). The same Python tool functions are also invoked directly by `ingest.py` and the HTTP handler — the agent is one *user* of the tool registry, not a separate persistence layer. Deterministic and non-deterministic flows share one source of truth.

### Graph shape

```
START → load_context → decide ──(retry?)──→ decide → finalize → END
                                          └──────────────────────→ finalize
```

- **`load_context`** — queries Supabase for non-system collections, ordered by `last_used_at DESC`. Recency comes from `assign_post` bumping the column on real inserts only.
- **`decide`** — LangChain chat model bound with the tool registry. The model can call `lookup_collection_by_name` (verify a name) and `request_create_collection` (persist a new one) inline. Up to `AGENT_MAX_RETRIES` (default 2) on a missing-name validation failure.
- **`finalize`** — emits the `DecisionEvent` returned to ingest/capture. Falls back to the Inbox collection when the LLM is unconfigured or all retries fail.

### Shared tool registry (`agent/tools.py`)

```python
list_candidate_collections()      # non-system, recency-ordered
lookup_collection_by_name(name)   # case-insensitive lookup
request_create_collection(name)   # idempotent create
assign_post(post_pk, id, source)  # idempotent attach
```

Each tool is `@tool`-decorated so it can be invoked by the LLM (tool calling) or directly as a Python function from `ingest.py` and the HTTP handlers. Write tools respect a module-level `DRY_RUN` flag set by `ingest.py --dry-run`, returning simulated responses instead of touching the DB.

### Talking-points cheat sheet (for FDE interviews)

- **State**: `AgentState` is a `TypedDict` with `messages` reducer from `langgraph`. Each node writes only the keys it owns.
- **Tools as the API surface**: same Python, two callers (LLM-driven / deterministic). Idempotency lives in SQL (`ON CONFLICT DO NOTHING`); tools don't re-implement it.
- **Retries as conditional edges**: `should_retry` returns either `"decide"` (loop) or `"finalize"` (give up). Cap is `max_attempts`.
- **Memory persistence**: `MemorySaver(checkpointer=...)` keyed by `thread_id = url`. Re-running the same URL resumes the prior checkpoint, observable via `graph.get_state(...)`.
- **Observability**: per-node structured stdout log (`{"node": "...", "run_id": "...", ...}`). Set `LANGCHAIN_API_KEY` and LangSmith tracing lights up automatically — no code change.
- **Provider switching**: `LLM_PROVIDER = ollama | azure | openai` selects the chat model factory inside `agent/llm.py`. One switch, one place to swap.
- **Dry-run**: tools read `agent.tools.DRY_RUN`. `ingest.py --dry-run` toggles it for the duration of `run_agent(...)` so the agent's writes are simulated without code duplication.

### Demo entry points

```bash
# 20-caption sanity smoke
uv run evals/agent_smoke.py

# Production path: send Telegram message → agent decides → SQL persists
uv run capture.py --dry-run          # safe to run, prints what *would* happen

# Direct call
uv run python -c "from agent import run_agent; print(run_agent({'url': '...', 'caption': '...', 'author': '...', 'media_type': 2}))"
```

## Roadmap

This is phase one of a larger project. Once the data pipeline is solid, here's what comes next.

- Transcription worker: run Whisper on saved reels to extract spoken content.
- Embedding worker: embed caption and transcript into pgvector for semantic search.
- LangGraph agent: a conversational interface over your saved content. Ask it "show me everything about compound lifts" or "summarize the AI tutorials I saved this week."
- Scheduled cloud sync: move the cron job to a proper scheduler, like Railway or Fly.io.

## Notes

- Instagram's private API occasionally rate-limits bulk fetches. The paginator handles this well. It keeps what it has collected and stops cleanly, rather than crashing.
- CDN URLs in video_url and thumbnail_url expire after a few hours. They get refreshed on every sync, through the ON CONFLICT DO UPDATE logic.
- This uses the unofficial Instagram private API. Use it responsibly, and only for your own account data.