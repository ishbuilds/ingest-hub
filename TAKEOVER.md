# ig-saves-manager takeover brief

Evidence baseline: repository `master` at `f3cf5c9` (2026-08-24), inspected on 2026-08-27. Production state is not represented in this repository and is marked with placeholders below. Claims labeled **inferred** have not been confirmed against a live system.

## Orientation

This is a single-account Instagram capture service intended to turn saved posts into an owned, queryable personal knowledge base (`README.md`, `pyproject.toml`). A long-running `capture.py` process accepts Instagram URLs from one authorized Telegram user or a bearer-authenticated HTTP API, fetches post metadata through Instagram's unofficial private API, writes PostgreSQL/Supabase rows, classifies posts into collections through a LangGraph LLM agent, and launches best-effort media persistence to MinIO. PostgreSQL is the metadata system of record; MinIO stores thumbnails and video-placeholder JSON, not actual video. The repository does not contain the production host, deployment automation, monitoring configuration, initial bulk-sync implementation, or a migration ledger. Scale, recovery objectives, and whether `f3cf5c9` is actually live remain `<OPERATOR_CONFIRMATION_REQUIRED>`.

## Non-negotiables

1. **All post metadata writes go through `db.upsert_media()` and `db.upsert_resources()`.** Instagram CDN URLs expire and are refreshed in place; the upserts preserve the stable Instagram `pk`, the full `raw_json`, and carousel identity `(post_pk, position)` (`db.py`, `schema.sql`). A direct insert/update can discard source data or split one Instagram post into inconsistent parent/resource records.

2. **Collection membership changes go through `ig_collections.assign_post()` and overrides remove only `source='llm_auto'`.** Membership is idempotent on `(post_pk, collection_id)`, `source` is the audit trail, and `last_used_at` advances only on a real new membership (`ig_collections.py`, `capture.py::_override_assign_sync`). Direct writes can corrupt recency ordering or remove intentional memberships.

3. **Treat `storage_bucket` plus `storage_*_key` as the canonical object pointer, while preserving the legacy `local_*_path` mirrors until every consumer is audited.** The first MinIO implementation wrote only legacy columns; commit `f3cf5c9` was the follow-up fix. `media_worker.py::_update_post_keys()` and `_update_resource_keys()` deliberately write both representations.

4. **Keep Instagram access public-first with authenticated fallback.** `instagram_access.py` explicitly tries `media_info_gql()` before lazily initializing the session and calling `media_info_v1()`. Removing `INSTAGRAM_SESSION_ID` sacrifices private/login-gated coverage; authenticating eagerly sends every lookup through the private API first. Do not trust a stored CDN URL after a 403: the media worker refreshes through this same path, upserts new URLs, and retries once.

5. **Keep live and dry-run agent execution serialized until the module-global flag is replaced.** `agent.tools.DRY_RUN` is explicitly thread-unsafe, while HTTP ingestion runs in worker threads (`ingest.py::_run_agent`, `capture.py::http_ingest`). Concurrent dry and live requests can make a live write simulate or a dry-run tool write. This is a code-level risk, not a confirmed incident.

6. **Every destructive, outward-facing, or production-touching action requires explicit human approval for that individual action.** This includes deployments, migrations, bucket creation/renames, object copies, credential rotation, failed-job replay, and production data repair. Approval for one action does not carry over to another.

## Read-in order

1. `TAKEOVER.md` — start with current traps, unresolved operator facts, and approval gates.
2. `schema.sql`, then `migrations/001_collections.sql` and `migrations/002_storage_keys.sql` in filename order — establish keys, cascades, backfills, and the schema/migration duplication before touching data.
3. `ingest.py` and `db.py` — follow the canonical seven-step transaction flow and stable Instagram identity/upsert rules.
4. `ig_collections.py` — understand name/slug uniqueness, membership attribution, and recency behavior.
5. `capture.py` — trace Telegram and HTTP entry points, in-memory interaction state, background media scheduling, and the shallow health check.
6. `media_worker.py` — trace CDN refresh, object-key layout, idempotency checks, legacy-column mirroring, and throttling.
7. `agent/runtime.py`, `agent/graph.py`, `agent/nodes.py`, `agent/tools.py`, and `agent/prompts.py` — distinguish deterministic database work from model-controlled selection and fallback behavior.
8. `docker-compose.yml`, `Dockerfile`, `.env.example`, and `pyproject.toml` — verify what the container actually starts and which external services remain manual.
9. `tests/` and `evals/agent_smoke.py` — run the hermetic public-first/fallback unit tests first; treat the agent smoke as an environment-dependent eval, not integration coverage.
10. `README.md` — use for intent only and verify every command against code. It contains a duplicated second half and references missing `classify_collections.py`/`taxonomy.json` artifacts.

There is no `AGENTS.md`, `CLAUDE.md`, `CONTRIBUTING`, `docs/`, ADR, handoff note, CI configuration, or release manifest in this repository as of the evidence baseline.

## Environment bootstrap

### From clone to a safe local process

1. Install Python 3.13, `uv`, PostgreSQL's `psql` client, and Docker. `pyproject.toml` requires Python `>=3.13`; `.python-version` requests 3.13.
2. Run `uv sync --frozen`. A stale Windows `.venv` in the inspected working copy could not launch (`A specified logon session does not exist`). On a fresh clone this directory will not exist. If encountered, recreating it is a local destructive action: get approval before deleting it, then rerun `uv sync --frozen`.
3. Copy `.env.example` to `.env`, remove the stray bare `************************` line, and fill placeholders. Never commit `.env`; `.gitignore` excludes it.
4. Use a non-production PostgreSQL database. Apply `schema.sql`, then migrations in filename order, with `ON_ERROR_STOP` enabled. See the migration playbook before applying `002`.
5. Start MinIO and create/configure a development bucket. The README's standalone container is not part of `docker-compose.yml`.
6. If `LLM_PROVIDER=ollama`, start Ollama and pull the configured model. OpenAI/Azure are optional; classification is designed to fall back, but a fallback is not proof the LLM path works.
7. Start on the host with `uv run capture.py --dry-run`. Startup reports that authenticated fallback is configured and prints an LLM ping, but authentication is lazy: startup does not validate the session, database schema, or MinIO.
8. Check `GET http://localhost:8787/v1/healthz`, then make one authorized dry-run ingest. The health endpoint is unauthenticated in code despite the README saying all routes require authorization, and it returns `ok` without probing Instagram, PostgreSQL, MinIO, Telegram, or the LLM.
9. Run `uv run media_worker.py --post-pks "<NON_PRODUCTION_POST_PK>" --dry-run`. Note that dry-run still reads PostgreSQL and attempts an image download, while deliberately skipping the Instagram refresh after a 403.
10. Run `uv run evals/agent_smoke.py` only against an approved non-production database/provider. It reads real captions and makes LLM calls; by default it suppresses agent tool writes, but it is not hermetic.

### Configuration inventory

| Concern | Variables | Classification and source |
|---|---|---|
| PostgreSQL/Supabase | `DATABASE_URL` | Secret DSN; production value location is `<SECRET_STORE>`. `DB_SSLMODE` is environment-specific, used by `db.py`, present locally, but missing from `.env.example`. |
| Instagram | `INSTAGRAM_SESSION_ID` | Secret session cookie used only after public GraphQL fails; required for complete private/login-gated coverage and expires/rotates outside this repo. |
| Telegram/API | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_CHAT_ID`, `INGEST_TOKEN` | Bot and bearer tokens are secret; chat ID is environment-specific/sensitive. The service is intentionally single-ID authorized. |
| HTTP bind | `CAPTURE_HOST`, `CAPTURE_PORT` | Environment-specific. Public URL/TLS/tunnel is `<CAPTURE_INGRESS>`, not represented here. |
| LLM | provider/model/host plus OpenAI/Azure/LangSmith keys | Keys are secret; provider, model, endpoint, tracing toggle, and project are environment-specific. `agent/llm.py` loads `.env` with `override=True`, unlike other modules. |
| MinIO/S3 | endpoint/access key/secret key/bucket/secure | Keys are secret; endpoint, bucket, and TLS flag are environment-specific. Data persistence and backup are `<MINIO_STORAGE_AND_BACKUP>`. |
| Agent/media tuning | retry count, smoke sample count, delays, timeout, optional user agent/cache TTL | Environment-specific. Defaults are split between `.env.example` and code; `COLLECTION_CACHE_TTL` and `MEDIA_USER_AGENT` are code-supported but undocumented in the template. |

Misconfiguration signals:

- Capture exits before serving: one of five mandatory variables is absent (`capture.py` startup validation). An invalid Instagram session is now detected only when public lookup fails and fallback is attempted.
- `LLM: x` at startup with `LLM_PROVIDER=ollama`: host/model is unreachable or not pulled. OpenAI/Azure startup only verifies presence of configuration, not a real provider call (`agent/llm.py::ping`).
- Ingest succeeds but logs `[media] ... worker error` or `MinIO unavailable`: metadata committed; media persistence is only best-effort and has failed.
- Dockerized capture cannot reach a host service through `localhost`: inside the container, that name means the capture container. Compose now overrides Ollama to `host.docker.internal:11434`; a local MinIO endpoint would still need a service name or blessed host gateway instead of `localhost:9000`.
- SQL errors mentioning `last_used_at` or `storage_*`: migrations are missing/incomplete, not an Instagram failure.
- `Public and authenticated Instagram media lookups both failed`: use the reported exception classes and runtime log to distinguish public blocking from an expired session, access restriction, or network failure.

## System map

```text
single Telegram user ----polling----> capture.py <----HTTPS?---- iOS/API client
                                         |
                                         | background thread per ingest
                                         v
Instagram private API ---> ingest.py ---> PostgreSQL/Supabase
                              |                 |
                              |                 +--> posts, carousel rows,
                              v                      collections, ingest_jobs
                       LangGraph agent
                              |
                   Ollama/OpenAI/Azure
                                         
PostgreSQL CDN URLs ---> media_worker.py ---> Instagram CDN
                              |
                              +-----------> MinIO/S3-compatible bucket
```

The only composed service is `capture`. PostgreSQL/Supabase, MinIO, Ollama/cloud LLM, Telegram, public ingress/TLS, backups, migrations, batch media runs, and scheduling are not automated by this repository. `capture.py` fires an in-process, non-durable media task after a successful ingest; a process restart can lose that task, so the batch worker is the recovery mechanism. There is no queue, scheduler, migration runner, CI/CD workflow, Git remote, release tag, or repository-level production configuration. The README's claims about bulk saved-post fetching, incremental sync, sync-run audit logs, and `classify_collections.py` are not backed by current files.

## Data model and invariants

- `saved_posts.pk` is the stable Instagram numeric identity; `code` is independently unique. `first_seen_at` is only a proxy for save time (`schema.sql`).
- `saved_post_resources` is only for carousel children and is unique by `(post_pk, position)`; deleting a post cascades to resources and memberships.
- A post may belong to multiple collections. An override removes only automatically created `llm_auto` memberships; it does not mean global “move from every collection.”
- `ingest_jobs` is an audit/retry table, not a queue. No worker polls pending jobs. `retry_failed_ingest_jobs()` exists as a Python API but has no CLI route.
- Collection `name` is case-insensitively unique and `slug` is globally unique. Creation retries slug suffixes in application code, not under a serialized database lock; concurrent same-name creation can still race.
- There are no check constraints for ingest status/source, no `updated_at` trigger, no RLS policies, and no stored procedures. Because tables are in Supabase's `public` schema, verify Data API grants/RLS before assuming direct-connection secrecy also protects the API.
- `schema.sql` embeds the content of migration `001` but not `002`; there is no schema-version table. Applied state must be established by introspection, not filenames or successful application startup.

## Operational playbooks

All commands below are templates. Replace placeholders without pasting secrets into tickets, chat, shell history, or this file.

### Deploy capture

**Approval:** explicit human approval required for each production deployment.

1. Confirm the requested commit, clean tree, rollback image/commit, and migration requirements.
2. On `<PRODUCTION_HOST>` in `<PRODUCTION_CHECKOUT>` run the blessed deployment command `<DEPLOY_COMMAND>`; repository evidence only suggests `docker compose up -d --build capture`.
3. Verify the running image/commit by `<DEPLOYED_REVISION_CHECK>`, then run the monitoring checklist below.

**Trap:** `docker compose up capture` is foreground, rebuild behavior is implicit, and Compose does not start MinIO or Ollama. The current file explicitly routes host Ollama but expects PostgreSQL and MinIO to exist at their `.env` endpoints. Do not call a healthy container a successful deployment until DB, bucket, Telegram, and a real ingest/media path pass.

### Monitor a release

1. Tail `<PRODUCTION_LOG_COMMAND>`; repository fallback is `docker compose logs -f --since 10m capture` on the host.
2. Check `/v1/healthz` for process liveness.
3. With separate approval for an outward-facing test, submit one known safe URL to an existing collection and confirm: HTTP/Telegram result, `ingest_jobs.status='done'`, one `saved_posts` row, expected membership/source, MinIO object existence, and populated `storage_bucket`/key.
4. Watch for Instagram login/rate-limit messages, agent fallback, media upload failures, and restart loops.

**Trap:** `/v1/healthz` always returns `{"ok": true}` once Starlette is alive and is unauthenticated. It is not readiness and cannot detect a broken DB, expired Instagram cookie, unreachable MinIO, unavailable LLM, or stopped Telegram polling.

### Inspect production logs and traces

- Runtime: `<PRODUCTION_LOG_COMMAND>` / `<LOG_DASHBOARD>`.
- Agent traces: `<LANGSMITH_PROJECT_URL>` if `LANGCHAIN_TRACING_V2=true` and a key is configured.
- Database audit: query `ingest_jobs` by absolute timestamp, status, source, and job ID.

Read-only query:

```sql
SELECT id, created_at, processed_at, source, status, result_pk, collection_id, error
FROM ingest_jobs
ORDER BY created_at DESC
LIMIT 50;
```

**Trap:** `agent/nodes.py` emits INFO structured logs through Python logging, but this repository never configures an INFO handler and Uvicorn is set to warning. Assume those node logs are absent until the production logging setup proves otherwise. There are no metrics or application traces beyond optional LangSmith.

### Access non-public infrastructure

1. Obtain per-action approval and access through `<VPN_OR_TUNNEL>`.
2. Use `<SUPABASE_DASHBOARD_OR_PSQL_PATH>` for PostgreSQL and `<MINIO_CONSOLE_OR_CLI_PATH>` for object storage.
3. Retrieve credentials from `<SECRET_STORE>`; never copy them into this document.

**Trap:** MinIO is self-hosted/S3-compatible **inferred** from the README and defaults, not a managed Supabase Storage bucket. Managed-service dashboards, IAM assumptions, lifecycle rules, and backup guarantees do not automatically apply.

### Debug ingest/classification

1. Start with the `ingest_jobs` row and runtime log; preserve the job ID and absolute time.
2. Validate URL parsing, then Instagram session access, then DB schema/upsert, then collection assignment, in that order (`ingest.py::_ingest_pipeline`).
3. For a classifier issue, check provider reachability, agent errors/tool calls, existence of the chosen collection, and whether Inbox fallback occurred.
4. Use `uv run ingest.py --url <URL> --dry-run` only with approved external Instagram/LLM access; it avoids DB writes but is not offline.

**Trap:** a public lookup failure is expected for some posts and is not proof that the post is gone; confirm whether authenticated fallback was attempted. Database upsert exceptions are still collapsed into “Database error,” so schema and constraint failures require runtime-log inspection.

### Recover media

```powershell
uv run media_worker.py --failed-only
uv run media_worker.py --post-pks "<PK1>,<PK2>" --dry-run
```

Use `--force` only after explicit approval and proof that replacement is required. Compare worker counters, DB keys, and MinIO objects after the run.

**Trap:** object existence is the idempotency check; any MinIO `stat_object` exception is treated as “missing.” A permission/network failure can therefore lead to an attempted overwrite. The one-post path also sleeps after any thumbnail attempt, including cache hits, despite the 2026-08-24 commit message claiming delays only follow actual uploads; only the batch path implements that condition.

### Inspect and run a migration

**Approval:** production schema or data changes require explicit approval, a fresh backup/restore point, target identity, reviewed SQL, and a rollback/repair plan.

Read-only preflight:

```sql
SELECT current_database(), current_user, now();
SELECT column_name FROM information_schema.columns
WHERE table_schema='public' AND table_name='saved_posts'
ORDER BY ordinal_position;
SELECT COUNT(*) FILTER (WHERE storage_thumbnail_key IS NOT NULL AND storage_bucket IS NULL)
       AS keys_without_bucket
FROM saved_posts;
```

For a new development database, apply with failure stopping enabled:

```powershell
psql $env:DATABASE_URL -v ON_ERROR_STOP=1 -f schema.sql
psql $env:DATABASE_URL -v ON_ERROR_STOP=1 -f migrations/001_collections.sql
psql $env:DATABASE_URL -v ON_ERROR_STOP=1 -c "SET app.minio_bucket = '<MINIO_BUCKET>'" -c "\i migrations/002_storage_keys.sql"
```

Then introspect columns/indexes and audit null buckets. Record target, SQL hash/commit, operator, start/end timestamps, and row counts in `<MIGRATION_LOG>`.

**Trap:** migration `002` gets the backfill bucket from `current_setting('app.minio_bucket', TRUE)`. The README's plain `psql ... -f` command never sets it, so keys can be backfilled with a null bucket. Re-running `002` will not repair those rows because its predicate requires both storage keys to be null. Any repair `UPDATE` is a separate production data change requiring separate approval.

### Replay failed ingestion

There is no CLI. From an approved environment, call `ingest.retry_failed_ingest_jobs(limit=<N>)` through a reviewed one-off invocation, beginning with a very small limit and capturing returned details.

**Trap:** replay reuses and resets the existing audit row, then contacts Instagram and writes production data. It is not a read-only retry preview, and failed jobs may represent permanent access/deletion/schema problems rather than transient rate limiting.

## Known-broken and open threads

| Since | State | Finding and evidence | Next confirmation/action |
|---|---|---|---|
| 2026-08-22 | **Broken in code; not fixed** | `ingest._resolve_target()` names its boolean parameter `create_collection`, shadowing the imported function, then calls the boolean for a missing named collection. Telegram/API “create while ingesting” raises `TypeError`; dry-run simulates success and will not expose it. | Reproduce in a non-production test, add regression coverage, then fix with approval for deployment. The separate `POST /v1/collections` path is not affected. |
| 2026-08-22 | **Broken in code; not fixed** | `agent.tools.request_create_collection()` and `agent.tools.assign_post()` close psycopg connections without `commit()` or an autocommit/context transaction. Returned success can be rolled back; auto-creation can then produce a vanished collection ID and a later FK failure. | Add transaction tests and explicit commit/context handling before relying on LLM-created collections. |
| 2026-08-22 | **Risk; bounded only by usage discipline** | Agent dry-run is a process-global, thread-unsafe flag, but capture serves concurrent threaded ingests. | Serialize live/dry agent calls or make dry-run request-scoped; until then, do not mix them concurrently. |
| 2026-08-24 | **Shipped; production unconfirmed** | Commit `f3cf5c9` fixed the media worker to populate `storage_bucket` and `storage_*_key` as well as legacy columns. | Confirm deployed revision, migration `002`, null-bucket audit, and representative objects/rows in production. |
| 2026-08-24 | **Potentially incomplete data** | Migration `002` can backfill `storage_bucket=NULL` unless a session GUC was set; the documented command omits it. | Operator must report how migration ran; audit both parent and resource tables. Repair only with separate approval. |
| 2026-08-24 | **Documentation stale** | README is duplicated, still documents removed trailing-text collection selection, claims all HTTP routes require auth although health does not, and references absent bulk classification files. | Rewrite after behavior and operator architecture are confirmed; do not use it as an operational source meanwhile. |
| 2026-08-27 | **Security posture unknown** | No RLS policies or grants are defined for Supabase `public` tables. | Inspect Supabase Data API exposure and database grants with the owner; do not change policies without an access-impact review. |
| 2026-08-27 | **Delivery/operations unknown** | No Git remote, CI/CD, production manifest, scheduler, backup policy, or durable log destination exists in-repo. | Fill operator placeholders and record the real deploy/access/backup paths here. |
| 2026-08-27 | **Verification gap** | Six stdlib unit tests now cover public-first metadata order, lazy authenticated fallback, missing-session behavior, client reuse, omission of the session cookie from the first CDN request, and cookie fallback after a CDN 403. There is still no database integration or end-to-end coverage. `evals/agent_smoke.py` needs a real DB and LLM, has no checked-in `golden.csv`, and may create simulated collection choices. The working copy's direct `.venv` launcher remains unusable, but `uv run` succeeded when allowed to access its managed external cache. | Add hermetic transaction tests for ingest/agent tools, then run a staged end-to-end public-success and authenticated-fallback ingest. |

Problems described as “fallback,” “best-effort,” or “shipped” above are not thereby fixed. In particular, Inbox fallback bounds classifier outages by preserving a post, but creates silent wrongness unless Inbox is reviewed; background media failure bounds ingest latency, but does not durably schedule recovery.

## Continuity protocol

- Use `HANDOFF.md` for per-session, per-deployment state: objective, exact revision/environment, commands/actions, approvals, observations with absolute timestamps, uncommitted work, and next checks. It does not exist yet; create it when active work begins.
- Keep durable, behavior-changing lessons in this `TAKEOVER.md`: invariants, confirmed infrastructure paths, repeatable playbooks, traps, and root causes. Promote a HANDOFF item only when evidence is reproducible or an operator has confirmed it; cite the proving file, commit, query, dashboard, or incident.
- Label outcomes precisely: **observed**, **inferred**, **bounded**, **root-caused**, **fixed in code**, **deployed**, and **verified in production** are separate states. Never collapse “bounded” into “fixed” or “merged” into “deployed.”
- Record approval scope per action. Do not write secrets, access tokens, session cookies, full DSNs, or private host credentials into either file.
- When a trap is removed, retain a short historical note if old data, old deployments, or rollback commits can still encounter it.

## First actions before any production data, infrastructure, or schema change

Report the following to the human owner and wait for action-specific approval:

1. Target environment identity: production host/path, deployed commit/image, Supabase project/database, MinIO bucket/endpoint, and public ingress—using identifiers, never credentials.
2. Current health evidence: process uptime/restarts, last 20 ingest job outcomes with absolute timestamps, Instagram login status, LLM provider/ping, and representative DB-to-object consistency.
3. Schema state: presence of all migration columns/indexes, migration `002` null-bucket counts for posts and resources, RLS/grant posture, and latest verified backup/restore point.
4. Proposed action: exact command/SQL, expected rows/services affected, external calls, estimated duration, rollback or repair path, and verification criteria.
5. Known risks relevant to the action, especially the create-collection transaction defects, global dry-run race, unauthenticated shallow health check, and non-durable media tasks.
6. A clear request for approval for that one action. Ask again for any subsequent deploy, migration, repair, replay, credential rotation, or externally visible test.

## Needs filling in by the operator

- `<PRODUCTION_HOST>`, `<PRODUCTION_CHECKOUT>`, `<DEPLOY_COMMAND>`, `<DEPLOYED_REVISION_CHECK>`, and confirmation that `f3cf5c9` is live.
- `<SUPABASE_DASHBOARD_OR_PSQL_PATH>`, production project identity, actual applied migration state, and `<MIGRATION_LOG>`.
- `<PRODUCTION_LOG_COMMAND>`, `<LOG_DASHBOARD>`, `<LANGSMITH_PROJECT_URL>`, and alert ownership.
- `<CAPTURE_INGRESS>` and `<VPN_OR_TUNNEL>`, including TLS/reverse-proxy/tunnel details.
- `<MINIO_CONSOLE_OR_CLI_PATH>`, `<MINIO_STORAGE_AND_BACKUP>`, bucket identity, restore procedure, and whether MinIO is actually self-hosted.
- `<SECRET_STORE>` and credential rotation owner/procedure for every external system.
- Confirmed user count, saved-post/object counts, acceptable downtime/data loss, and recovery objectives.
- Current known incidents/open work as of 2026-08-27, including new-collection failures and storage-key/backfill verification.
