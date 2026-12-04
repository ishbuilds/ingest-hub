# Changelog — ingest-hub

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Compiled from the project's commit history; each entry references its commit.
Going forward, every change pushed to main adds an entry here.

## [Unreleased]

### Fixed
- `overnight_backfill.sh` now skips trailing pauses on partial/final batches,
  stops Phase 2 immediately when `media_worker.py` makes no forward progress
  (avoiding repeated 300s sleeps on no-op batches), lowers thumbnail batch
  pause to `PAUSE_THUMBS=60` (only when images were uploaded), and adds
  `RUN_SOCIAL`/`RUN_THUMBS`/`RUN_REELS`/`RUN_REINDEX` toggles.
- `backfill_reels.py` now skips reels that already have an active, `skipped`,
  or `failed` row in `reel_jobs`, preventing dead/unavailable reels from being
  re-enqueued on every `--limit` batch and tripping the overnight circuit
  breaker. Pass `--include-failed` to explicitly retry prior failures.

### Added
- `overnight_backfill.sh`: paced, resumable overnight batch runner for the NAS
  Docker Compose stack covering X/Threads images, Instagram thumbnails, Reel
  video queue batches (with a failure circuit breaker), and pending RAG
  embeddings.

### Changed
- Upgraded `instagrapi` from `2.18.16` to `3.2.25` (with `pillow` `13.0.0`) to
  pick up the updated public GraphQL `doc_id` (`27830990013244856`), updated
  `PolarisPostRootQuery` variables, and removal of the retired legacy
  `query_hash` lookup.

### Added
- `TELEGRAM_ALLOWED_CHAT_ID` now accepts several Telegram user/chat IDs
  separated by commas (e.g. `111,222`), so more than one account can use the
  capture bot. A single ID still works unchanged; an invalid entry fails
  startup validation with a clear message.

### Fixed
- The reel worker now probes storage for an existing video object *before*
  downloading: if a previous run uploaded the video but was killed before the
  DB update, the retry reuses the object instead of re-downloading it.
  (`89d44a24`)

### Added
- `backfill_reels.py --collection <name>`: only enqueue reels in the named
  collection (matched case-insensitively); combines with `--limit`. Unknown
  names print the available collections instead of failing. (`d9f71b90`)

### Changed
- `INSTAGRAM_SESSION_ID` is now optional for the capture service: startup
  validation no longer requires it. Instagram lookup stays public-first and
  the session cookie remains a fallback-only path when configured. (`fe5a2195`)
- The reel worker now checks a stored video URL's signed expiry (`oe` param)
  before downloading: already-expired URLs skip the doomed public attempt and
  its cookie retry and go straight to the metadata refresh. Backfill jobs no
  longer burn two guaranteed-403 requests (one of them authenticated) per
  reel; the cookie stays a fallback-only path.

### Fixed
- `backfill_reels.py` no longer crashes before enqueueing anything: the
  literal `%` in the `LIKE '%.placeholder.json'` pattern is now escaped as
  `%%`, which `psycopg` requires (it raised `psycopg.ProgrammingError`
  otherwise). Added `tests/test_backfill_reels.py` to guard the pattern.

## [2026-10-01]

### Fixed
- Reel worker now recovers stale `processing` jobs on startup: orphaned jobs
  are reset to `pending`, so a SIGKILLed/OOM container can no longer leave
  them stuck forever (`process_reel_job` is idempotent, so this is safe).
  Added a `reel_queue_status.py` one-shot report with per-status counts, the
  oldest pending job, and recent failures. (`d50d068c`)
- Reel enqueue failures are now confined to a savepoint: a queue failure
  (e.g. a missing `reel_jobs` table) rolls back only the enqueue instead of
  poisoning the whole ingest transaction. (`c2d8937e`)
- The X thread-walk no longer crashes when the API returns `replying_to` as a
  plain screen-name string instead of `{"screen_name": ...}`; both walk sites
  now handle both shapes. (`81f1022a`)

## [2026-09-30]

### Added
- Reel video archival: a job queue plus worker that downloads Reel videos and
  uploads them to S3. (`54371dcd`)
- `backfill_social_media.py`: attaches S3 storage keys to older social-media
  rows. (`deecf7fc`)
- Re-ingesting a deleted post now preserves its S3 storage key and re-links
  the existing archived object (a DB delete no longer loses the media).
  (`fb96e240`)
- X Article acquisition, self-contained inside the vendored `xthread2md`
  (no external dependency). (`e36239d6`)
- MIT License. (`009aed03`)

### Changed
- Project renamed to **ingest-hub**. (`55ebf3b4`)
- Docs rewritten in plain language; stale docs dropped. (`d8395859`)

## [2026-09-23] – [2026-09-25]

### Added
- X and Threads post ingestion with a shared pgvector RAG store; Reels are
  embedded inline. (`63713bb3`)
- Embeddings via Azure Foundry, Ollama, and any OpenAI-compatible provider.
  (`b89675a0`)
- `social_post_collections` junction table for organizing posts into
  collections. (`715852c3`)
- Platform-aware Telegram bot messages and help text. (`b026d9d9`)
- Test coverage for multi-part Threads ingestion. (`57720e81`)

### Fixed
- The social ingest correction pass is hardened. (`b51b6359`)
- Clear error message for unsupported URLs in the Telegram bot. (`020bff2f`)

## [2026-09-05]

### Added
- Live progress updates and stage logging for ingests. (`f9a774f1`)
- User-authored notes column on saved posts. (`f5278214`)

### Fixed
- Agent import routing that sent every post to Inbox. (`8571f4be`)
- Media worker trigger on Telegram ingest paths. (`cc5dbc69`)

## [2026-08-28]

### Added
- LLM support for `max_completion_tokens` and reasoning effort. (`707b235a`)

### Changed
- Package layout refactored; assorted bugs fixed. (`07b3e246`)
- Instagram media now tries the public CDN first and falls back to login.
  (`32a9ec53`)

## [2026-08-24] – [2026-08-25]

### Added
- MinIO media worker; storage keys persisted in the database. (`4a903443`)

### Changed
- Collection search, URL-only parsing, and media worker fixes. (`b90a3d50`)
- Media worker setup and storage schema documented. (`2e239e4b`)

## [2026-08-22]

### Added
- LangGraph agent that classifies posts into collections. (`d327ff31`)
- Initial commit: Telegram bot captures Instagram saves into Postgres.
  (`fa4125d2`)

### Changed
- Dry-run and live ingest paths unified. (`44693165`)

## [2026-09-24]

### Added
- Full X Articles ingested via the carrying post URL. (`f89566d9`)
- Social media images downloaded to S3. (`dd0ef9ca`)

### Changed
- README and agent guide rewritten for the social pipeline. (`34dfc7d9`)

### Removed
- The web clipper experiment. (`a1ca6c00`)
