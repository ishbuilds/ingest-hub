"""agent — LangGraph agentic classifier for ingest_hub.

Public surface:
    run_agent(post) -> DecisionEvent
    DecisionEvent   - dataclass returned to callers
    tools           - registry of @tool-decorated functions (also used by deterministic paths)
    is_configured() - LLM env readiness check (capture.py uses this)
    ping()          - LLM reachability check

Deterministic and non-deterministic flows share the same tools.
"""

from ingest_hub.agent.runtime import run_agent
from ingest_hub.agent.state import DecisionEvent
from ingest_hub.agent import tools
from ingest_hub.agent.llm import is_configured, ping

__all__ = ["run_agent", "DecisionEvent", "tools", "is_configured", "ping"]
