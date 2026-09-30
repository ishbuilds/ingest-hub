"""agent.state — AgentState TypedDict and DecisionEvent dataclass.

AgentState is the schema flowing through the graph. DecisionEvent is
the immutable result returned to deterministic callers (ingest.py,
capture.py) — they don't see the LangChain internals.
"""
from __future__ import annotations

import dataclasses
import time
from typing import Annotated, Any

from langchain_core.messages import BaseMessage
from langgraph.graph.message import add_messages
from typing_extensions import TypedDict


class AgentState(TypedDict, total=False):
    # Post being classified (always present)
    url: str
    caption: str
    author: str | None
    media_type: int | None

    # Loaded by load_context from the DB
    candidates: list[dict]

    # Built incrementally by decide node; finalized by finalize
    decision: dict | None
    new_collection_name: str | None
    reasoning: str

    # Retry control — decide can route back to itself at most max_attempts
    attempt: int
    max_attempts: int

    # Observability
    tool_log: list[dict]
    errors: list[str]
    started_at: float
    finished_at: float | None

    # LangChain message thread (managed by add_messages reducer)
    messages: Annotated[list[BaseMessage], add_messages]


@dataclasses.dataclass
class DecisionEvent:
    """Immutable result returned to deterministic callers."""

    ok: bool
    collection_id: str | None = None
    collection_name: str | None = None
    new_collection_name: str | None = None
    new_collection_id: str | None = None
    created_collection: bool = False
    reasoning: str = ""
    tool_calls: list[dict] = dataclasses.field(default_factory=list)
    attempt_count: int = 0
    latency_ms: int = 0
    errors: list[str] = dataclasses.field(default_factory=list)

    @classmethod
    def from_state(cls, state: dict[str, Any], started_at: float | None = None) -> "DecisionEvent":
        decision = state.get("decision") or {}
        finished = state.get("finished_at") or time.monotonic()
        s = started_at if started_at is not None else state.get("started_at") or finished
        return cls(
            ok=bool(decision.get("ok", False)),
            collection_id=decision.get("collection_id"),
            collection_name=decision.get("collection_name"),
            new_collection_name=decision.get("new_collection_name"),
            new_collection_id=decision.get("new_collection_id"),
            created_collection=bool(decision.get("created_collection", False)),
            reasoning=str(decision.get("reasoning", "") or ""),
            tool_calls=list(state.get("tool_log", [])),
            attempt_count=int(state.get("attempt", 0)),
            latency_ms=int(max(0, (finished - s) * 1000)),
            errors=list(state.get("errors", [])),
        )

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)
