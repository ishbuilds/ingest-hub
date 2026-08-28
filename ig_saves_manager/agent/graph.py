"""agent.graph — Build and compile the LangGraph StateGraph.

Graph shape:
    START -> load_context -> decide -*-> finalize -> END
                              (retry on missing decision + attempts left)

MemorySaver is keyed by URL so re-runs of the same URL resume from
the last checkpoint (great for debugging and demos).
"""
from __future__ import annotations

from functools import lru_cache

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from ig_saves_manager.agent.nodes import decide, finalize, load_context, should_retry
from ig_saves_manager.agent.state import AgentState


@lru_cache(maxsize=1)
def build_graph():
    """Construct the compiled agent graph (singleton)."""
    builder = StateGraph(AgentState)
    builder.add_node("load_context", load_context)
    builder.add_node("decide", decide)
    builder.add_node("finalize", finalize)

    builder.add_edge(START, "load_context")
    builder.add_edge("load_context", "decide")
    builder.add_conditional_edges(
        "decide",
        should_retry,
        {
            "decide": "decide",
            "finalize": "finalize",
        },
    )
    builder.add_edge("finalize", END)

    return builder.compile(checkpointer=MemorySaver())


def reset_graph_cache() -> None:
    """Drop the lru_cache — used after monkey-patched test fixtures."""
    build_graph.cache_clear()
