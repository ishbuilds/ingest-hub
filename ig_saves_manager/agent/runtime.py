"""agent.runtime — run_agent entry point used by ingest.py / capture.py.

Single thin wrapper that:
  1. Builds initial state from the caller-supplied post dict.
  2. Compiles the graph (cached) and invokes with thread_id=url.
  3. Returns a DecisionEvent — never raises.
"""
from __future__ import annotations

import os
import time
from typing import Any

from ig_saves_manager.agent.graph import build_graph
from ig_saves_manager.agent.state import AgentState, DecisionEvent


def run_agent(post: dict[str, Any]) -> DecisionEvent:
    """Run the agent and return a DecisionEvent (never raises)."""
    url = (post or {}).get("url") or ""
    if not url:
        return DecisionEvent(
            ok=False,
            errors=["missing url in post dict"],
            latency_ms=0,
            reasoning="no url provided",
        )

    state_in: AgentState = {
        "url": url,
        "caption": (post.get("caption") or "").strip(),
        "author": post.get("author"),
        "media_type": post.get("media_type"),
        "candidates": [],
        "decision": None,
        "new_collection_name": None,
        "reasoning": "",
        "attempt": 0,
        "max_attempts": int(os.getenv("AGENT_MAX_RETRIES", "2")),
        "tool_log": [],
        "errors": [],
        "started_at": time.monotonic(),
        "finished_at": None,
        "messages": [],
    }

    cfg = {"configurable": {"thread_id": url}}
    started = state_in["started_at"]
    try:
        graph = build_graph()
        final = graph.invoke(state_in, config=cfg)
        return DecisionEvent.from_state(final, started_at=started)
    except Exception as e:
        return DecisionEvent(
            ok=False,
            errors=[f"graph crashed: {e}"],
            attempt_count=state_in["attempt"],
            latency_ms=int((time.monotonic() - started) * 1000),
            reasoning=f"agent exception: {e}",
        )
