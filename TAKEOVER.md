# ig-saves-manager takeover brief

Evidence baseline: inspected on 2026-09-25 on `main`. Local correction-pass
changes are present in the working tree, so inspect `git status` before
editing. Live deployment, production data, provider accounts, and applied
migrations were not inspected.

## Current product boundary

The service ingests only:

- Instagram posts, Reels, and carousels;
- X status-post URLs and recoverable reply-parent ancestors;
- Threads post, short, and share links, including thread context exposed by the
  public page payload.

Generic webpage clipping and dedicated X Article extraction were removed in
`fb36cec`. Direct `x.com/i/article/...` URLs are rejected with guidance to send
the carrying status post. Historical migration `007` tables remain in the
database, but web clips are not part of the active MyBrainHub Posts UI/OpenAPI
surface and the pipeline does not populate or index them.

## End-to-end flows

### Instagram

1. Parse and normalize the URL.
2. Create or reset an `ingest_jobs` audit row.
3. Fetch public metadata first, using `INSTAGRAM_SESSION_ID` only as fallback.
4. Upsert `saved_posts` and ordered `saved_post_resources`.
5. Use an explicit collection or the LangGraph classifier with Inbox fallback.
6. Mark the job done.
7. Attempt non-fatal embedding and schedule best-effort media persistence.

### X and Threads

1. Parse the submitted post URL and create an ingest job.
2. Fetch through vendored `xthread2md` using FxTwitter-compatible APIs for X or
   public Relay/JSON-LD payloads for Threads.
3. Normalize the returned post sequence and render one Markdown document.
4. Upsert one `social_posts` row per returned part using
   `(platform, post_id)`; all parts share `thread_root_id`.
5. Attempt per-row embedding and record the root on the job.
6. Both Telegram and HTTP social capture schedule best-effort social image
   persistence for successful non-dry-run ingests.

For X, "thread" means the linked post plus its same-author reply-parent
ancestors. The provider enforces same-author membership (case-insensitive) and
stops at the first cross-author parent. A root URL does not reveal future
replies; link a later reply to reconstruct earlier same-author parts.

## Verified evidence

```powershell
uv run python -m unittest discover -s tests -v
```

Result on 2026-09-25: 57 tests passed. Coverage includes Instagram public/
authenticated fallback, media triggering/download behavior, progress handling,
mocked multi-part social upserts, same-author X self-reply chain enforcement,
concurrent pacing logic, social media scheduling guards, HTTP/Telegram social
capture behavior, and embedded_at preservation SQL. It does not prove live
provider behavior, database migrations, object storage, embeddings, Telegram,
or deployment.

## Highest-priority improvements

1. ~~**Fix the social completeness contract.**~~ Done: same-author enforcement
   with provider fixture tests. Forward discovery remains a limitation.
2. ~~**Make retry language honest.**~~ Done: "provider unavailable; failure
   recorded for operator retry."
3. ~~**Align capture paths.**~~ Done: HTTP social ingestion now schedules
   social media persistence consistently with Telegram.
4. ~~**Make shared state concurrency-safe.**~~ Done: `_pace()` uses a
   `threading.Lock`. Agent dry-run state remains module-global; see below.
5. ~~**Stop unnecessary re-embedding.**~~ Done: `embedded_at` preserved via
   `CASE ... IS DISTINCT FROM` when text/markdown_doc is unchanged.
6. **Add database integration tests.** Unit mocks do not verify job transitions,
   upsert/rollback behavior, pgvector writes, or real schema compatibility.
7. **Adopt migration history.** Numbered SQL files alone do not prove which
   schema a deployed database has applied.
8. ~~**Repair test isolation.**~~ Done: `test_five_part_thread` patch leak
   fixed; the replacement patch is registered in `self._patches` for cleanup.

## Other known risks

- Inline embedding and in-process media tasks are non-fatal and non-durable.
- `object_exists()` treats every storage error as absence.
- `post_chunks.embedding` is committed as `vector(1536)`; every writer and
  reader must use the same model and dimension.
- Health is process liveness only.
- Public social providers and page payloads have no compatibility guarantee.
- The design is single-owner and has no tenant isolation.

## Safe next slice

Add disposable database-backed integration checks for ingest job transitions,
social upserts, and chunk writes. That is the smallest release-prep slice that
adds real confidence without reopening generic article ingestion.

## Operator questions

- Which commit is deployed, if any?
- Which migrations are applied in the target Supabase database?
- Is Storj authoritative despite the retained `MINIO_*` variable names?
- Is partial X ancestor capture acceptable, or is complete root-to-last-part
  reconstruction required?
- Who owns failed-ingest replay, media/embedding backfills, monitoring, and
  backups?

## Catch-up gate

`READY WITH CONDITIONS` for continued release work. The supported scope is
clear and 57 hermetic unit tests pass, but database integration evidence,
clean-environment verification, and production state remain unresolved.
