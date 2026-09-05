"""agent.nodes — Node functions for the LangGraph StateGraph.

Each node is a plain function: (state) -> Partial[AgentState].

Decision-routing is encoded in graph.py via add_conditional_edges.

Time.monotonic() is used for latency; log() helper writes a one-line
JSON record per node entry/exit so docker logs / LangSmith traces
have a consistent shape.
"""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from ig_saves_manager.agent.llm import get_chat_model, is_configured
from ig_saves_manager.agent.prompts import SYSTEM_PROMPT, final_answer_schema_hint, user_prompt
from ig_saves_manager.agent.tools import ALL_TOOLS

log = logging.getLogger("agent")


def _log(node: str, run_id: str, **fields: Any) -> None:
    """Single-line structured log so multiple runs can be split by run_id."""
    payload = {"ts": time.time(), "node": node, "run_id": run_id, **fields}
    log.info(json.dumps(payload, default=str))


def _run_id(url: str) -> str:
    """Stable per-URL run id so logs from retries are correlatable."""
    import hashlib
    return "r-" + hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]


def load_context(state: dict) -> dict:
    """Hydrate candidates from the DB (non-system, recency-ordered)."""
    rid = _run_id(state["url"])
    started = state.get("started_at") or time.monotonic()
    candidates = state.get("candidates") or []
    if not candidates:
        from ig_saves_manager.agent.tools import list_candidate_collections
        try:
            candidates = list_candidate_collections.invoke({})
        except Exception as e:
            _log("load_context", rid, error=str(e), failed=True)
            candidates = []
    _log("load_context", rid, n_candidates=len(candidates))
    coll_names = [c.get("name", "?") for c in candidates]
    print(f"[agent] loaded {len(candidates)} candidates: {coll_names}", flush=True)
    return {
        "candidates": candidates,
        "started_at": started,
        "attempt": state.get("attempt", 0),
        "max_attempts": state.get("max_attempts", 2),
        "tool_log": state.get("tool_log", []),
        "errors": state.get("errors", []),
    }


def _extract_json(text: str) -> dict | None:
    """Tolerant JSON extraction from the model's final reply.

    Handles whitespace, leading prose, and accidental ```json fences.
    """
    if not text:
        return None
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    # Find first JSON object
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    snippet = text[start:end + 1]
    try:
        obj = json.loads(snippet)
        return obj if isinstance(obj, dict) else None
    except (ValueError, TypeError):
        return None


def _awaiting_tool_calls(ai: AIMessage) -> list[dict]:
    return [
        {"name": tc.get("name"), "args": tc.get("args")}
        for tc in (ai.tool_calls or [])
    ]


def decide(state: dict) -> dict:
    """Run the LLM with tools bound.

    The model can call lookup_collection_by_name / request_create_collection
    inline. After its first response with no tool_calls, we parse the
    returned JSON, validate, and either accept or schedule a retry.
    """
    rid = _run_id(state["url"])
    attempt = int(state.get("attempt", 0)) + 1
    max_attempts = int(state.get("max_attempts", 2))

    if not is_configured():
        _log("decide", rid, attempt=attempt, skipped=True, reason="LLM not configured")
        return {
            "attempt": attempt,
            "new_collection_name": None,
            "decision": None,
            "errors": list(state.get("errors", [])) + ["LLM not configured"],
        }

    model = get_chat_model()
    if model is None:
        _log("decide", rid, attempt=attempt, skipped=True, reason="model unavailable")
        return {
            "attempt": attempt,
            "new_collection_name": None,
            "decision": None,
            "errors": list(state.get("errors", [])) + ["model unavailable"],
        }

    bound = model.bind_tools(ALL_TOOLS)
    retry_suffix = final_answer_schema_hint() if attempt > 1 else ""
    user = user_prompt(
        caption=state.get("caption", ""),
        author=state.get("author"),
        media_type=state.get("media_type"),
        candidates=state.get("candidates", []),
    ) + retry_suffix
    msgs = [
        SystemMessage(content=SYSTEM_PROMPT),
        HumanMessage(content=user),
    ]

    # Append prior tool + AI exchanges if this is a retry
    for m in state.get("messages", []) or []:
        msgs.append(m)

    print(
        f"[agent] prompt attempt={attempt} n_candidates={len(state.get('candidates', []))} "
        f"caption_len={len(state.get('caption', ''))} author={state.get('author')!r}",
        flush=True,
    )
    print(f"[agent] user_prompt:\n{user}", flush=True)

    try:
        ai = bound.invoke(msgs)
    except Exception as e:
        print(f"[agent] LLM invoke failed attempt={attempt} error={e}", flush=True)
        _log("decide", rid, attempt=attempt, error=str(e))
        return {
            "attempt": attempt,
            "decision": None,
            "errors": list(state.get("errors", [])) + [f"LLM invoke: {e}"],
        }

    tool_log = list(state.get("tool_log", []))
    new_messages: list = []

    # If the model issued tool calls, execute them and persist the exchange
    if ai.tool_calls:
        # Build a lookup-by-name dict from current candidates for cheap validation
        new_messages.append(ai)
        for tc in ai.tool_calls:
            name = tc.get("name")
            args = tc.get("args") or {}
            print(f"[agent] tool_call attempt={attempt} name={name} args={args}", flush=True)
            try:
                tool_obj = next(t for t in ALL_TOOLS if t.name == name)
                result = tool_obj.invoke(args)
                content = result if isinstance(result, str) else json.dumps(result, default=str)
            except Exception as e:
                content = json.dumps({"error": str(e)})
                tool_log.append({"name": name, "args": args, "error": str(e)})
            else:
                tool_log.append({"name": name, "args": args, "result_repr": str(content)[:200]})
            new_messages.append(ToolMessage(content=content, tool_call_id=tc.get("id", "")))

        # Ask the model for the final answer
        try:
            follow = bound.invoke(msgs + new_messages)
        except Exception as e:
            print(f"[agent] follow-up invoke failed attempt={attempt} error={e}", flush=True)
            _log("decide", rid, attempt=attempt, error=f"follow-up invoke: {e}")
            return {
                "attempt": attempt,
                "messages": new_messages,
                "tool_log": tool_log,
                "decision": None,
                "errors": list(state.get("errors", [])) + [f"LLM follow-up: {e}"],
            }
        new_messages.append(follow)
        final_text = (follow.content or "")
        print(f"[agent] LLM response (after tools) attempt={attempt}:\n{final_text[:2000]}", flush=True)
        obj = _extract_json(final_text)
    else:
        new_messages.append(ai)
        final_text = ai.content or ""
        print(f"[agent] LLM response attempt={attempt}:\n{final_text[:2000]}", flush=True)
        obj = _extract_json(final_text)

    _log(
        "decide", rid, attempt=attempt,
        n_tool_calls=len(_awaiting_tool_calls(ai)),
        parsed_ok=bool(obj),
    )
    print(
        f"[agent] parse result attempt={attempt} "
        f"parsed_ok={bool(obj)} tool_calls={len(_awaiting_tool_calls(ai))}",
        flush=True,
    )

    if not obj:
        print(f"[agent] could not parse JSON from LLM response attempt={attempt}", flush=True)
        return {
            "attempt": attempt,
            "messages": new_messages,
            "tool_log": tool_log,
            "decision": None,
            "errors": list(state.get("errors", [])) + ["could not parse JSON answer"],
        }

    try:
        return _validate_decision(obj, state, attempt, new_messages, tool_log, rid)
    except Exception as e:
        print(f"[agent] _validate_decision crashed attempt={attempt} error={e}", flush=True)
        _log("decide", rid, attempt=attempt, error=f"validate crashed: {e}")
        return {
            "attempt": attempt,
            "messages": new_messages,
            "tool_log": tool_log,
            "decision": None,
            "errors": list(state.get("errors", [])) + [f"validate crashed: {e}"],
        }


def _validate_decision(obj: dict, state: dict, attempt: int,
                       new_messages: list, tool_log: list, rid: str) -> dict:
    """Convert raw model JSON into our internal decision shape.

    Looks up the chosen existing name; if missing, schedules a retry
    up to max_attempts. Tool failures are caught here so the graph
    never crashes on transient DB errors (e.g. missing migration column).
    """
    from ig_saves_manager.agent.tools import lookup_collection_by_name

    existing_name = (obj.get("collection_name") or "").strip() or None
    new_name = (obj.get("new_collection_name") or "").strip() or None
    reasoning = (obj.get("reasoning") or "").strip()
    print(
        f"[agent] parsed decision attempt={attempt} "
        f"collection_name={existing_name!r} "
        f"new_collection_name={new_name!r} reasoning={reasoning!r}",
        flush=True,
    )

    base = {
        "attempt": attempt,
        "messages": new_messages,
        "tool_log": tool_log,
        "new_collection_name": new_name,
        "reasoning": reasoning,
        "errors": state.get("errors", []),
    }

    if not existing_name and not new_name:
        print(f"[agent] no collection chosen attempt={attempt}", flush=True)
        return {**base, "decision": None,
                "errors": base["errors"] + ["no collection chosen"]}

    if existing_name:
        try:
            lookup = lookup_collection_by_name.invoke({"name": existing_name})
        except Exception as e:
            print(f"[agent] lookup exception attempt={attempt} name={existing_name!r} error={e}", flush=True)
            _log("decide", rid, attempt=attempt, retry="lookup_exception",
                 name=existing_name, error=str(e))
            base["errors"] = base["errors"] + [f"lookup failed: {e}"]
            base["decision"] = None
            return base
        if lookup.get("found"):
            print(f"[agent] validated attempt={attempt} collection={lookup['name']!r} id={lookup['id']}", flush=True)
            base["decision"] = {
                "ok": True,
                "collection_id": lookup["id"],
                "collection_name": lookup["name"],
                "new_collection_name": None,
                "new_collection_id": None,
                "created_collection": False,
                "reasoning": reasoning,
            }
            return base
        _log("decide", rid, attempt=attempt, retry="existing_name not found",
             name=existing_name)
        print(f"[agent] collection not found attempt={attempt} name={existing_name!r}", flush=True)
        return {**base, "decision": None,
                "errors": base["errors"] + [f"existing name not found: {existing_name}"]}

    # Only new_name picked
    if new_name and len(new_name) <= 40:
        created = _create_safe(state, new_name, reasoning, base)
        if created:
            print(f"[agent] created new collection attempt={attempt} name={new_name!r} id={created['collection_id']}", flush=True)
            base["decision"] = created
            return base
        print(f"[agent] new collection creation failed attempt={attempt} name={new_name!r}", flush=True)
    elif new_name and len(new_name) > 40:
        print(f"[agent] new collection name too long attempt={attempt} name={new_name!r}", flush=True)

    return {**base, "decision": None}


def _create_safe(state: dict, name: str, reasoning: str, base: dict) -> dict | None:
    """Call request_create_collection and shape the decision on success."""
    from ig_saves_manager.agent.tools import request_create_collection
    try:
        out = request_create_collection.invoke({"name": name})
    except Exception as e:
        base["errors"] = base["errors"] + [f"create failed: {e}"]
        return None
    if not out.get("created"):
        if out.get("error"):
            base["errors"] = base["errors"] + [f"create error: {out['error']}"]
        return None
    return {
        "ok": True,
        "collection_id": out["id"],
        "collection_name": out["name"],
        "new_collection_name": out["name"],
        "new_collection_id": out["id"],
        "created_collection": True,
        "reasoning": reasoning,
    }


def finalize(state: dict) -> dict:
    """Last node. Sets finished_at and ensures we always have a decision.

    If a previous attempt produced no decision (no LLM, missing config, etc.)
    and we've exhausted retries, finalize falls back to Inbox. Tool
    failures during the fallback are caught so the graph never crashes.
    """
    rid = _run_id(state["url"])
    decision = state.get("decision")
    finished_at = time.monotonic()
    if not decision:
        from ig_saves_manager.agent.tools import lookup_collection_by_name
        errors_summary = "; ".join(state.get("errors", [])) or "(none)"
        print(
            f"[agent] falling back to Inbox attempts={state.get('attempt', 0)} "
            f"errors=[{errors_summary}]",
            flush=True,
        )
        try:
            inbox = lookup_collection_by_name.invoke({"name": "Inbox"})
        except Exception as e:
            errors = list(state.get("errors", [])) + [f"inbox fallback failed: {e}"]
            decision = {"ok": False, "reasoning": f"inbox fallback failed: {e}"}
            _log(
                "finalize", rid,
                ok=False, attempts=state.get("attempt", 0),
                latency_ms=int((finished_at - (state.get("started_at") or finished_at)) * 1000),
                error=str(e),
            )
            return {"decision": decision, "finished_at": finished_at, "errors": errors}
        if inbox.get("found"):
            decision = {
                "ok": True,
                "collection_id": inbox["id"],
                "collection_name": inbox["name"],
                "new_collection_name": None,
                "new_collection_id": None,
                "created_collection": False,
                "reasoning": state.get("reasoning") or "fell back to Inbox",
            }
        else:
            decision = {"ok": False, "reasoning": state.get("reasoning") or "no Inbox found"}
    _log(
        "finalize", rid,
        ok=decision.get("ok", False),
        chosen=decision.get("collection_name"),
        created=decision.get("created_collection", False),
        attempts=state.get("attempt", 0),
        latency_ms=int((finished_at - (state.get("started_at") or finished_at)) * 1000),
    )
    return {"decision": decision, "finished_at": finished_at}


def should_retry(state: dict) -> str:
    """Conditional routing after decide.

    Retry only if the decision is missing AND we have attempts left.
    Otherwise finalize.
    """
    if state.get("decision"):
        return "finalize"
    if int(state.get("attempt", 0)) < int(state.get("max_attempts", 2)):
        return "decide"
    return "finalize"
