"""agent.llm — Provider-switched chat model factory.

Single source of truth for which LLM the agent talks to. Driven by
LLM_PROVIDER env var (ollama | azure | openai). Used by:
  - nodes.decide (LangChain bind_tools calls)
  - is_configured / ping (capture.py status checks)
"""
from __future__ import annotations

import os
import urllib.error
import urllib.request

from dotenv import load_dotenv

load_dotenv(override=True)

LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "").strip().lower()

# OpenAI / OpenAI-compatible (OpenRouter, etc.)
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
OPENAI_BASE_URL = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
OPENAI_MAX_COMPLETION_TOKENS = os.environ.get("OPENAI_MAX_COMPLETION_TOKENS", "").strip()
OPENAI_REASONING_EFFORT = os.environ.get("OPENAI_REASONING_EFFORT", "").strip().lower()


def _openai_request_options() -> dict:
    options: dict = {}
    if OPENAI_MAX_COMPLETION_TOKENS:
        try:
            max_tokens = int(OPENAI_MAX_COMPLETION_TOKENS)
        except ValueError:
            max_tokens = 0
        if max_tokens > 0:
            options["max_completion_tokens"] = max_tokens
    if OPENAI_REASONING_EFFORT in {"none", "low", "medium", "high", "xhigh"}:
        options["reasoning_effort"] = OPENAI_REASONING_EFFORT
    return options

# Azure OpenAI (deployment-style URL)
AZURE_OPENAI_API_KEY = os.environ.get("AZURE_OPENAI_API_KEY", "")
AZURE_OPENAI_ENDPOINT = os.environ.get("AZURE_OPENAI_ENDPOINT", "").rstrip("/")
AZURE_OPENAI_DEPLOYMENT = os.environ.get("AZURE_OPENAI_DEPLOYMENT", "")
AZURE_OPENAI_API_VERSION = os.environ.get("AZURE_OPENAI_API_VERSION", "2024-08-01-preview")

# Ollama
def _normalize_ollama_host(raw: str) -> str:
    raw = (raw or "").strip().rstrip("/")
    if raw.startswith("http://") or raw.startswith("https://"):
        return raw
    host_part = raw.split(":")[0] if raw else ""
    port_part = raw.split(":")[1] if ":" in raw else "11434"
    host = "localhost" if host_part in ("0.0.0.0", "") else host_part
    return f"http://{host}:{port_part}"


OLLAMA_HOST = _normalize_ollama_host(os.environ.get("OLLAMA_HOST", "http://localhost:11434"))
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.1")


def get_chat_model(temperature: float = 0):
    """Return a LangChain chat model bound to LLM_PROVIDER.

    None is returned if the provider is not configured; callers fall
    back to a non-LLM path.
    """
    provider = LLM_PROVIDER
    if provider == "openai":
        if not OPENAI_API_KEY:
            return None
        from langchain_openai import ChatOpenAI
        return ChatOpenAI(
            model=OPENAI_MODEL,
            api_key=OPENAI_API_KEY,
            base_url=OPENAI_BASE_URL,
            temperature=temperature,
            **_openai_request_options(),
        )
    if provider == "azure":
        if not (AZURE_OPENAI_API_KEY and AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_DEPLOYMENT):
            return None
        from langchain_openai import AzureChatOpenAI
        return AzureChatOpenAI(
            azure_deployment=AZURE_OPENAI_DEPLOYMENT,
            azure_endpoint=AZURE_OPENAI_ENDPOINT,
            api_key=AZURE_OPENAI_API_KEY,
            api_version=AZURE_OPENAI_API_VERSION,
            temperature=temperature,
        )
    if provider == "ollama":
        from langchain_ollama import ChatOllama
        return ChatOllama(model=OLLAMA_MODEL, base_url=OLLAMA_HOST, temperature=temperature)
    return None


def is_configured() -> bool:
    provider = LLM_PROVIDER
    if provider == "openai":
        return bool(OPENAI_API_KEY)
    if provider == "azure":
        return bool(AZURE_OPENAI_API_KEY and AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_DEPLOYMENT)
    if provider == "ollama":
        return True  # local; reachability checked at call time
    return False


def ping() -> tuple[bool, str]:
    if not is_configured():
        if not LLM_PROVIDER:
            return False, "LLM_PROVIDER not set — agent disabled (Inbox fallback)"
        return False, f"LLM provider '{LLM_PROVIDER}' missing env vars — agent disabled"
    if LLM_PROVIDER == "ollama":
        try:
            req = urllib.request.Request(f"{OLLAMA_HOST}/api/tags", method="GET")
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = resp.read().decode("utf-8")
            import json as _json
            models = [m.get("name", "") for m in _json.loads(data).get("models", [])]
            bare = OLLAMA_MODEL.split(":")[0]
            if OLLAMA_MODEL in models or any(m.startswith(bare) for m in models):
                return True, f"ollama reachable — model '{OLLAMA_MODEL}' available"
            avail = ", ".join(models) if models else "(none pulled)"
            return False, f"ollama reachable but model '{OLLAMA_MODEL}' not found (available: {avail})"
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as e:
            return False, f"ollama unreachable at {OLLAMA_HOST}: {e}"
    return True, f"{LLM_PROVIDER} configured (not verified)"
