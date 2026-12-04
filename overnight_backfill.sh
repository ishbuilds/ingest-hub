#!/usr/bin/env bash
# overnight_backfill.sh — paced, resumable overnight media + embedding backfill.
#
# Runs inside the NAS ingest-hub directory against the running Docker Compose
# stack (capture + reel-worker). All tunables can be overridden via env vars,
# e.g.: REEL_BATCH=10 PAUSE_BETWEEN_BATCHES=600 ./overnight_backfill.sh
set -uo pipefail

# ── Tunables (override via environment variables) ─────────────────────────────
SOCIAL_BATCH="${SOCIAL_BATCH:-50}"                  # X/Threads threads per batch
THUMB_BATCH="${THUMB_BATCH:-40}"                    # IG posts + carousel resources per batch
REEL_BATCH="${REEL_BATCH:-20}"                      # IG reels enqueued per batch (reel-worker uses 4 threads)
REINDEX_BATCH="${REINDEX_BATCH:-100}"               # Text embedding rows per batch

PAUSE_BETWEEN_BATCHES="${PAUSE_BETWEEN_BATCHES:-300}"   # Pause between IG batches (seconds)
PAUSE_SOCIAL="${PAUSE_SOCIAL:-30}"                      # Pause between X/Threads batches (seconds)
REEL_POLL_SECONDS="${REEL_POLL_SECONDS:-30}"            # Poll interval while waiting for reel-worker
REEL_DRAIN_TIMEOUT="${REEL_DRAIN_TIMEOUT:-3600}"        # Max seconds to wait for one reel batch to drain
MAX_NEW_REEL_FAILURES="${MAX_NEW_REEL_FAILURES:-5}"     # Circuit breaker: abort reels if a batch adds >= N failures
MAX_BATCHES_PER_PHASE="${MAX_BATCHES_PER_PHASE:-50}"    # Safety cap per phase
RUN_REINDEX="${RUN_REINDEX:-1}"                         # Set to 0 to skip text embeddings

LOG_FILE="${LOG_FILE:-overnight_backfill_$(date +%Y%m%d_%H%M%S).log}"

log() {
  printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" | tee -a "$LOG_FILE"
}

run_in_capture() {
  docker compose exec -T capture "$@" 2>&1 | tee -a "$LOG_FILE"
}

reel_status_count() {
  local status_key="$1"
  local out="$2"
  printf '%s\n' "$out" | awk -v k="${status_key}:" '$1 == k { print $2; exit }'
}

# Verify capture + reel-worker are up before starting
if ! docker compose ps --status running --services | grep -qx 'capture'; then
  log "ERROR: capture container is not running. Run 'docker compose up -d' first."
  exit 1
fi
if ! docker compose ps --status running --services | grep -qx 'reel-worker'; then
  log "ERROR: reel-worker container is not running. Run 'docker compose up -d' first."
  exit 1
fi

log "=== Overnight backfill started (log: $LOG_FILE) ==="

# ── Phase 1: X & Threads images ───────────────────────────────────────────────
log "--- Phase 1: X / Threads images (batch=$SOCIAL_BATCH) ---"
for ((i = 1; i <= MAX_BATCHES_PER_PHASE; i++)); do
  log "[social] batch $i"
  out="$(run_in_capture python backfill_social_media.py --limit "$SOCIAL_BATCH")"
  rc=${PIPESTATUS[0]}
  if ((rc != 0)); then
    log "[social] exited with code $rc; stopping social phase."
    break
  fi
  if grep -q "No threads need media backfill." <<<"$out"; then
    log "[social] all caught up."
    break
  fi
  uploaded="$(sed -n 's/.*uploaded=\([0-9]*\).*/\1/p' <<<"$out" | tail -n1)"
  skipped="$(sed -n 's/.*skipped=\([0-9]*\).*/\1/p' <<<"$out" | tail -n1)"
  if [[ "${uploaded:-0}" == "0" && "${skipped:-0}" == "0" ]]; then
    log "[social] no forward progress (remaining items failing); stopping social phase."
    break
  fi
  log "[social] pausing ${PAUSE_SOCIAL}s..."
  sleep "$PAUSE_SOCIAL"
done

# ── Phase 2: Instagram thumbnails & carousel images ───────────────────────────
log "--- Phase 2: Instagram thumbnails (batch=$THUMB_BATCH) ---"
for ((i = 1; i <= MAX_BATCHES_PER_PHASE; i++)); do
  log "[thumbs] batch $i"
  out="$(run_in_capture python media_worker.py --failed-only \
    --posts-limit "$THUMB_BATCH" \
    --resources-limit "$THUMB_BATCH")"
  rc=${PIPESTATUS[0]}
  if ((rc != 0)); then
    log "[thumbs] exited with code $rc; stopping thumbnail phase."
    break
  fi
  posts_seen="$(awk '/posts_seen/ { print $3; exit }' <<<"$out")"
  res_seen="$(awk '/resources_seen/ { print $3; exit }' <<<"$out")"
  if [[ "${posts_seen:-0}" == "0" && "${res_seen:-0}" == "0" ]]; then
    log "[thumbs] all caught up."
    break
  fi
  log "[thumbs] pausing ${PAUSE_BETWEEN_BATCHES}s..."
  sleep "$PAUSE_BETWEEN_BATCHES"
done

# ── Phase 3: Instagram Reel videos (enqueued in batches, drained by reel-worker)
log "--- Phase 3: Instagram Reel videos (batch=$REEL_BATCH) ---"
for ((i = 1; i <= MAX_BATCHES_PER_PHASE; i++)); do
  status_before="$(docker compose exec -T capture python reel_queue_status.py --failures 0 2>&1)"
  pending_before="$(reel_status_count pending "$status_before")"
  processing_before="$(reel_status_count processing "$status_before")"
  failed_before="$(reel_status_count failed "$status_before")"

  if ((${pending_before:-0} > 0 || ${processing_before:-0} > 0)); then
    log "[reels] queue already active (pending=${pending_before:-0} processing=${processing_before:-0}); waiting to drain first..."
  else
    log "[reels] batch $i: enqueueing up to $REEL_BATCH reels"
    out="$(run_in_capture python backfill_reels.py --limit "$REEL_BATCH")"
    rc=${PIPESTATUS[0]}
    if ((rc != 0)); then
      log "[reels] backfill_reels.py exited $rc; stopping reel phase."
      break
    fi
    if grep -q "No reels need video backfill." <<<"$out"; then
      log "[reels] all caught up."
      break
    fi
    enqueued="$(awk '/^Enqueued / { print $2; exit }' <<<"$out")"
    if [[ "${enqueued:-0}" == "0" ]]; then
      log "[reels] 0 new jobs enqueued; stopping reel phase."
      break
    fi
  fi

  # Wait for reel-worker to drain the current batch
  waited=0
  while true; do
    sleep "$REEL_POLL_SECONDS"
    waited=$((waited + REEL_POLL_SECONDS))
    status_now="$(docker compose exec -T capture python reel_queue_status.py --failures 0 2>&1)"
    pending_now="$(reel_status_count pending "$status_now")"
    processing_now="$(reel_status_count processing "$status_now")"
    done_now="$(reel_status_count done "$status_now")"
    failed_now="$(reel_status_count failed "$status_now")"
    log "[reels] progress: pending=${pending_now:-?} processing=${processing_now:-?} done=${done_now:-?} failed=${failed_now:-?}"

    if ((${pending_now:-0} == 0 && ${processing_now:-0} == 0)); then
      break
    fi
    if ((waited >= REEL_DRAIN_TIMEOUT)); then
      log "[reels] timed out waiting ${REEL_DRAIN_TIMEOUT}s for batch to drain; stopping reel phase."
      break 2
    fi
  done

  new_failures=$(( ${failed_now:-0} - ${failed_before:-0} ))
  if ((new_failures >= MAX_NEW_REEL_FAILURES)); then
    log "[reels] CIRCUIT BREAKER: $new_failures new failures in this batch (threshold=$MAX_NEW_REEL_FAILURES). Stopping to protect Instagram rate limit/session."
    run_in_capture python reel_queue_status.py --failures 10 >/dev/null
    break
  fi

  log "[reels] batch $i drained cleanly (new_failures=$new_failures). Pausing ${PAUSE_BETWEEN_BATCHES}s..."
  sleep "$PAUSE_BETWEEN_BATCHES"
done

# ── Phase 4: Pending RAG text embeddings (optional) ───────────────────────────
if ((RUN_REINDEX == 1)); then
  log "--- Phase 4: Pending RAG embeddings (batch=$REINDEX_BATCH) ---"
  for ((i = 1; i <= MAX_BATCHES_PER_PHASE; i++)); do
    log "[reindex] batch $i"
    out="$(run_in_capture python reindex.py --pending-only --batch "$REINDEX_BATCH")"
    rc=${PIPESTATUS[0]}
    if ((rc != 0)); then
      log "[reindex] exited $rc (embeddings disabled or error); stopping reindex phase."
      break
    fi
    if grep -q "social_posts embedded: 0, saved_posts embedded: 0" <<<"$out"; then
      log "[reindex] all caught up."
      break
    fi
    sleep 10
  done
fi

log "=== Overnight backfill finished ==="
run_in_capture python reel_queue_status.py --failures 10 >/dev/null
