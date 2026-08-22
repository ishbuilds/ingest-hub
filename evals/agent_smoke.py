"""evals/agent_smoke.py — N-caption sanity check for the LangGraph agent.

Pulls N recent captions from saved_posts, runs each through run_agent(),
prints one JSON line per result, and exits non-zero if any run errored.

Set AGENT_SMOKE_N to change the sample size (default 20).
Optional: provide evals/golden.csv with columns caption,expected_collection
to get a hit-rate report on top.
"""
from __future__ import annotations

import csv
import json
import os
import sys
from pathlib import Path

# Ensure the project root is on sys.path so `db` and `agent` resolve
# regardless of how the script is invoked (direct, -m, dotted path).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv

load_dotenv()

from db import get_conn
from agent import run_agent
import agent.tools as _agent_tools


GOLDEN_PATH = Path(__file__).with_name("golden.csv")


def _load_golden() -> dict[str, str]:
    if not GOLDEN_PATH.exists():
        return {}
    out: dict[str, str] = {}
    with GOLDEN_PATH.open("r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            cap = (row.get("caption") or "").strip()
            exp = (row.get("expected_collection") or "").strip()
            if cap and exp:
                out[cap] = exp
    return out


def _sample_captions(conn, n: int) -> list[dict]:
    """Read N most recent posts with non-empty captions."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT pk, code, caption, author_username, media_type
            FROM saved_posts
            WHERE caption IS NOT NULL AND length(trim(caption)) > 5
            ORDER BY taken_at DESC NULLS LAST, pk DESC
            LIMIT %s
            """,
            (n,),
        )
        rows = cur.fetchall()
    return [
        {
            "pk": r[0],
            "code": r[1],
            "caption": (r[2] or "").strip(),
            "author": r[3],
            "media_type": r[4],
        }
        for r in rows
    ]


def main() -> int:
    n = int(os.environ.get("AGENT_SMOKE_N", "20"))
    golden = _load_golden()
    golden_hits = 0
    golden_total = 0
    errors = 0

    conn = get_conn()
    try:
        sample = _sample_captions(conn, n)
    finally:
        conn.close()

    if not sample:
        print(json.dumps({"event": "no_sample", "requested": n}), default=str)
        return 1

    for post in sample:
        post_url = f"https://www.instagram.com/reel/{post['code']}/"
        # Default to dry-run so the smoke can be replayed against staging DBs
        # without mutating them. Set AGENT_DRY_RUN=false to exercise writes.
        _agent_tools.set_dry_run(
            os.environ.get("AGENT_DRY_RUN", "true").lower() not in ("0", "false", "no")
        )
        try:
            event = run_agent({
                "url": post_url,
                "caption": post["caption"],
                "author": post.get("author"),
                "media_type": post.get("media_type"),
            })
        finally:
            _agent_tools.set_dry_run(False)
        line = {
            "pk": post["pk"],
            "code": post["code"],
            "caption": post["caption"][:120],
            "ok": event.ok,
            "chosen": event.collection_name,
            "created": event.created_collection,
            "new_name": event.new_collection_name,
            "reasoning": (event.reasoning or "")[:160],
            "tool_calls": [tc.get("name") for tc in event.tool_calls],
            "attempts": event.attempt_count,
            "latency_ms": event.latency_ms,
            "errors": event.errors,
        }
        if golden:
            cap_key = post["caption"].strip()
            if cap_key in golden:
                golden_total += 1
                hit = golden[cap_key].lower() == (event.collection_name or "").lower()
                line["golden_expected"] = golden[cap_key]
                line["golden_hit"] = hit
                if hit:
                    golden_hits += 1
        if not event.ok or event.errors:
            errors += 1
        print(json.dumps(line, default=str))

    summary = {
        "event": "summary",
        "n": len(sample),
        "errors": errors,
        "golden_total": golden_total or None,
        "golden_hits": golden_hits or None,
        "golden_accuracy": (
            round(golden_hits / golden_total, 3) if golden_total else None
        ),
    }
    print(json.dumps(summary, default=str))

    return 0 if errors == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
