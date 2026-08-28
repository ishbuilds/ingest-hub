"""agent — LangGraph agentic classifier for ig-saves-manager.

Public surface:
    run_agent(post) -> DecisionEvent
    DecisionEvent   - dataclass returned to callers
    tools           - registry of @tool-decorated functions (also used by deterministic paths)
    is_configured() - LLM env readiness check (capture.py uses this)
    ping()          - LLM reachability check

Deterministic and non-deterministic flows share the same tools.
"""

from ig_saves_manager.agent.runtime import run_agent
from ig_saves_manager.agent.state import DecisionEvent
from ig_saves_manager.agent import tools
from ig_saves_manager.agent.llm import is_configured, ping

__all__ = ["run_agent", "DecisionEvent", "tools", "is_configured", "ping"]
