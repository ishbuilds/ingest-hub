# ig-saves-manager takeover brief

Evidence baseline: local `main` at `c5a6334` on 2026-09-23 (pushed to
`origin/main`). The repository was clean before this documentation pass and
matches `origin/main`. Production deployment, data counts, and migration state
were not inspected.

## What this service owns

The service captures Instagram, X/Threads, and generic web content; writes the
shared Supabase schema; performs initial Instagram collection assignment;
persists selected media; and builds the shared pgvector retrieval index.
MyBrainHub is the downstream authenticated API/UI and owns later organization,
notes, browsing, chat presentation, and deletion of social/web records.

## End-to-end flows

### Instagram

1. Parse and normalize a post/reel/carousel URL.
2. Create or reset an `ingest_jobs` audit row.
3. Fetch public metadata first; lazily use `INSTAGRAM_SESSION_ID` only on public
   failure.
4. Upsert `saved_posts` and `saved_post_resources` by stable Instagram IDs.
5. Assign an explicit collection, or run the LangGraph classifier and fall back
   to Inbox.
6. Commit the ingest job.
7. Attempt non-fatal embedding and schedule best-effort media persistence.

### X and Threads

1. Dispatch by URL host and fetch through the vendored `xthread2md` provider.
2. Normalize a full thread and render one shared Markdown document.
3. Upsert every part into `social_posts` using `(platform, post_id)`.
4. Attempt per-part embedding; leave null `embedded_at` values for backfill.
5. Record the root post on `ingest_jobs` and optionally persist images.

### Web articles

1. Reject dedicated social/Instagram routes and unsupported X article shells.
2. Fetch with a browser TLS fingerprint, extract main content/metadata with
   Trafilatura, and convert it to Markdown.
3. Upsert `web_clips` using a deterministic URL hash.
4. Attempt embedding and record `result_web_clip_id` on the ingest job.

## Key invariants and risks

- The schema is shared with MyBrainHub and has no migration ledger. Confirm
  table/column/index state before running SQL in any long-lived environment.
- `post_chunks.embedding` is `vector(1536)` in migration `005`. Model/provider
  changes must preserve dimension or include a reviewed schema migration and a
  full reindex.
- Inline embedding and media work are non-fatal. This preserves capture but can
  leave incomplete storage/index state until a worker/backfill runs.
- The agent dry-run flag is module-global while capture uses worker threads.
  Do not mix live and dry-run requests concurrently.
- Social fetching uses a module-global pacing timestamp without a lock. Treat
  the 1.5-second gap as best-effort under concurrent requests.
- `object_exists()` treats every storage exception as “missing,” so permission
  or network failures can trigger an upload attempt.
- Health is liveness-only and public. It does not verify Postgres, Telegram,
  Instagram, storage, or model providers.
- X `/i/article/...` URLs cannot be fetched anonymously; send the carrying
  status URL so FxTwitter can return the article body.
- `web_clip_collections.web_clip_id` is not declared as a foreign key in
  migration `007`; deletion is therefore handled explicitly by MyBrainHub.

## Verification state

Present tests cover Instagram public/fallback behavior, media triggering and
downloads, progress reporting, and multi-part social ingest. There are no
hermetic database integration tests for the complete Instagram/social/web +
embedding transaction paths.

On 2026-09-23:

- `uv run python -m unittest discover -s tests -v` could not start because `uv`
  needed to download `tld==0.13.2` and the local certificate chain was rejected.
- System Python ran four Instagram-access tests but lacked Telegram/MinIO
  dependencies and could not load the full suite.
- No live database, source-provider, storage, or model smoke test was run.

## Safe next checks

1. Repair the local trusted-certificate/dependency environment without changing
   the lockfile, then run the full unit suite.
2. Add database-backed integration coverage for web clips, social collection
   membership, job finalization, and embedding rollback/retry behavior.
3. Confirm the real applied migrations and vector dimension in the target
   database.
4. Confirm which S3-compatible provider is authoritative and whether both
   Instagram and social image workers target the same bucket consumed by
   MyBrainHub.
5. Confirm deployment, scheduling/backfill, monitoring, and backup ownership;
   none is proven by this repository alone.

## Operator questions

- Is `c5a6334` deployed anywhere, and what commit is production actually using?
- Is Storj now the production object store despite the pipeline retaining
  `MINIO_*` variable names?
- Which migrations have been applied in production, especially `005`-`007`?
- Is capture expected to remain single-user/single-bot, or is multi-user
  isolation planned?
- Who runs failed-ingest replay, media backfills, and embedding backfills, and
  on what schedule?
- Are social posts and web clips meant to receive automatic collection
  assignment during ingestion, or only later through MyBrainHub?
