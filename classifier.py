"""classifier.py — LLM topic classification (multi-provider, stdlib-only, fail-soft).

Providers selected via LLM_PROVIDER: ollama | azure | openai.
Every call fails soft: on any error/timeout/misconfiguration it returns an
empty result so callers can fall back to a default collection.
"""
import json
import os
import urllib.error
import urllib.request

from dotenv import load_dotenv

load_dotenv(override=True)

LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "").strip().lower()

# Provider config (read lazily so imports never crash)
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
OPENAI_BASE_URL = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")

AZURE_OPENAI_API_KEY = os.environ.get("AZURE_OPENAI_API_KEY", "")
AZURE_OPENAI_ENDPOINT = os.environ.get("AZURE_OPENAI_ENDPOINT", "").rstrip("/")
AZURE_OPENAI_DEPLOYMENT = os.environ.get("AZURE_OPENAI_DEPLOYMENT", "")
AZURE_OPENAI_API_VERSION = os.environ.get("AZURE_OPENAI_API_VERSION", "2024-08-01-preview")


def _normalize_ollama_host(raw: str) -> str:
    """Convert Ollama's server-side OLLAMA_HOST value to a connectable URL.

    Ollama's installer sets OLLAMA_HOST to a bind address like '0.0.0.0' or
    '0.0.0.0:11434'.  Our client code needs a full URL like
    'http://localhost:11434'.  If the value already has a scheme, use it as-is.
    """
    raw = raw.strip().rstrip("/")
    if raw.startswith("http://") or raw.startswith("https://"):
        return raw
    # Strip any scheme-less host; replace bind-all address with localhost.
    host_part = raw.split(":")[0]
    port_part = raw.split(":")[1] if ":" in raw else "11434"
    host = "localhost" if host_part in ("0.0.0.0", "") else host_part
    return f"http://{host}:{port_part}"


OLLAMA_HOST = _normalize_ollama_host(os.environ.get("OLLAMA_HOST", "http://localhost:11434"))
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.1")

_TIMEOUT = int(os.environ.get("LLM_TIMEOUT", "60"))


def is_configured() -> bool:
    """True if the selected provider has the env it needs to run."""
    if LLM_PROVIDER == "openai":
        return bool(OPENAI_API_KEY)
    if LLM_PROVIDER == "azure":
        return bool(AZURE_OPENAI_API_KEY and AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_DEPLOYMENT)
    if LLM_PROVIDER == "ollama":
        return True  # local server; reachability checked at call time
    return False


def ping() -> tuple[bool, str]:
    """Lightweight reachability check for the configured LLM provider.

    Returns (ok, message) — does not make a chat/completion call.
    For ollama: GET /api/tags.  For openai/azure: validates config only
    (no API call to avoid cost/latency).
    """
    if not is_configured():
        if not LLM_PROVIDER:
            return False, "LLM_PROVIDER not set — classification disabled (Inbox fallback)"
        return False, f"LLM provider '{LLM_PROVIDER}' missing required env vars — classification disabled"

    if LLM_PROVIDER == "ollama":
        url = f"{OLLAMA_HOST}/api/tags"
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            models = [m["name"] for m in data.get("models", [])]
            if OLLAMA_MODEL in models or any(m.startswith(OLLAMA_MODEL.split(":")[0]) for m in models):
                return True, f"ollama reachable — model '{OLLAMA_MODEL}' available"
            available = ", ".join(models) if models else "(none pulled)"
            return False, f"ollama reachable but model '{OLLAMA_MODEL}' not found (available: {available})"
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as e:
            return False, f"ollama unreachable at {OLLAMA_HOST}: {e}"

    if LLM_PROVIDER == "openai":
        return True, f"openai configured — model '{OPENAI_MODEL}' (key set, not verified)"

    if LLM_PROVIDER == "azure":
        return True, f"azure openai configured — deployment '{AZURE_OPENAI_DEPLOYMENT}' (key set, not verified)"

    return False, f"unknown LLM_PROVIDER '{LLM_PROVIDER}'"


def _post_json(url: str, payload: dict, headers: dict) -> dict | None:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError, OSError):
        return None


def _use_json_mode() -> bool:
    """Decide whether to send response_format=json_object.

    Auto: only for the official OpenAI API.  Custom base URLs (OpenRouter, etc.)
    may reject it.  Override with OPENAI_JSON_MODE=true|false.
    """
    mode = os.environ.get("OPENAI_JSON_MODE", "auto").strip().lower()
    if mode == "true":
        return True
    if mode == "false":
        return False
    return OPENAI_BASE_URL.rstrip("/").endswith("api.openai.com/v1")


def _chat(messages: list[dict], *, max_tokens: int = 800) -> str | None:
    """Return the assistant message content string, or None on any failure.

    JSON output is requested from every provider.
    """
    if LLM_PROVIDER == "openai":
        payload = {
            "model": OPENAI_MODEL,
            "messages": messages,
            "temperature": 0,
            "max_tokens": max_tokens,
        }
        if _use_json_mode():
            payload["response_format"] = {"type": "json_object"}
        resp = _post_json(
            f"{OPENAI_BASE_URL}/chat/completions",
            payload,
            {"Authorization": f"Bearer {OPENAI_API_KEY}"},
        )
        if not resp:
            return None
        try:
            return resp["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            return None

    if LLM_PROVIDER == "azure":
        url = (
            f"{AZURE_OPENAI_ENDPOINT}/openai/deployments/{AZURE_OPENAI_DEPLOYMENT}"
            f"/chat/completions?api-version={AZURE_OPENAI_API_VERSION}"
        )
        resp = _post_json(
            url,
            {
                "messages": messages,
                "temperature": 0,
                "max_tokens": max_tokens,
                "response_format": {"type": "json_object"},
            },
            {"api-key": AZURE_OPENAI_API_KEY},
        )
        if not resp:
            return None
        try:
            return resp["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            return None

    if LLM_PROVIDER == "ollama":
        resp = _post_json(
            f"{OLLAMA_HOST}/api/chat",
            {
                "model": OLLAMA_MODEL,
                "messages": messages,
                "stream": False,
                "format": "json",
                "options": {"temperature": 0},
            },
            {},
        )
        if not resp:
            return None
        try:
            return resp["message"]["content"]
        except (KeyError, TypeError):
            return None

    return None


def _parse_categories(content: str | None) -> list[str]:
    if not content:
        return []
    try:
        obj = json.loads(content)
    except (ValueError, TypeError):
        return []
    cats = obj.get("categories") if isinstance(obj, dict) else None
    if not isinstance(cats, list):
        return []
    return [str(c).strip() for c in cats if str(c).strip()]


def propose_taxonomy(samples: list[str], k: int = 15) -> list[dict]:
    """Propose ~k distinct topic categories from caption samples.

    Returns a list of {"name": str, "description": str}. Empty on failure.
    """
    if not is_configured() or not samples:
        return []
    joined = "\n".join(f"- {s[:300]}" for s in samples if s)
    system = "You organize saved social-media posts into clean topic collections."
    user = (
        f"From these caption samples, propose {k} distinct, non-overlapping topic "
        "categories to organize the whole library. Names must be short (<=40 chars), "
        "Title Case, human-friendly, with no duplicates or near-duplicates.\n"
        'Return JSON only: {"categories": [{"name": "...", "description": "..."}]}\n\n'
        f"Samples:\n{joined}"
    )
    content = _chat(
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        max_tokens=1500,
    )
    if not content:
        return []
    try:
        obj = json.loads(content)
        cats = obj.get("categories", [])
    except (ValueError, TypeError):
        return []
    out = []
    seen = set()
    for c in cats:
        if isinstance(c, dict):
            name = str(c.get("name", "")).strip()
            desc = str(c.get("description", "")).strip()
        else:
            name, desc = str(c).strip(), ""
        if name and name.lower() not in seen and len(name) <= 40:
            seen.add(name.lower())
            out.append({"name": name, "description": desc})
    return out


def classify_text(text: str, categories: list[str]) -> list[str]:
    """Return up to 2 categories (from the given list) that best fit the text.

    Returns [] if nothing fits or on any failure, so the caller can fall back.
    """
    if not is_configured() or not text or not categories:
        return []
    cat_list = ", ".join(categories)
    system = "You tag a saved social-media post with 1 or 2 topic categories from a fixed list."
    user = (
        f"Allowed categories: {cat_list}\n\n"
        f"Post:\n{text[:800]}\n\n"
        "Pick the 1 or 2 best-fitting categories using the EXACT strings above. "
        'If none fit, return an empty list. Return JSON only: {"categories": ["..."]}'
    )
    content = _chat(
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        max_tokens=100,
    )
    picked = _parse_categories(content)
    # Keep only valid categories, preserve order, cap at 2
    valid_lower = {c.lower(): c for c in categories}
    out = []
    for p in picked:
        key = p.lower()
        if key in valid_lower and valid_lower[key] not in out:
            out.append(valid_lower[key])
        if len(out) == 2:
            break
    return out


def classify_text_or_suggest(text: str, categories: list[str]) -> dict:
    """Like classify_text, but can also suggest a NEW collection name and reasoning.

    Returns {"categories": list[str], "new_collection": str | None, "reasoning": str}.
    - categories: up to 2 existing collection names that fit (exact match)
    - new_collection: a suggested name if none of the existing ones fit
    - reasoning: a short explanation of the choice (for dry-run / debug)
    Both categories and new_collection can be populated (e.g. one existing + one new).
    Fails soft: {"categories": [], "new_collection": None, "reasoning": ""} on any error.
    """
    if not is_configured() or not text:
        return {"categories": [], "new_collection": None, "reasoning": ""}
    if not categories:
        system = "You name a topic collection for a saved social-media post."
        user = (
            f"Post:\n{text[:800]}\n\n"
            "Suggest a short (<=40 chars), Title Case collection name for this post. "
            "Explain your choice in one sentence. "
            'Return JSON only: {"categories": [], "new_collection": "...", "reasoning": "..."}'
        )
    else:
        cat_list = ", ".join(categories)
        system = (
            "You organize saved social-media posts into topic collections. "
            "You prefer reusing existing collections when they fit."
        )
        user = (
            f"Existing collections: {cat_list}\n\n"
            f"Post:\n{text[:800]}\n\n"
            "Pick 1 or 2 best-fitting collections from the EXISTING list above "
            "(use exact names). If the post doesn't fit any existing collection, "
            "suggest a NEW short (<=40 chars) Title Case collection name. "
            "You may return both existing and new. "
            "Explain your choice in one sentence. "
            'Return JSON only: {"categories": ["..."], "new_collection": "...", "reasoning": "..."}'
        )
    content = _chat(
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        max_tokens=250,
    )
    if not content:
        return {"categories": [], "new_collection": None, "reasoning": ""}
    try:
        obj = json.loads(content)
    except (ValueError, TypeError):
        return {"categories": [], "new_collection": None, "reasoning": ""}
    if not isinstance(obj, dict):
        return {"categories": [], "new_collection": None, "reasoning": ""}

    # Validate existing picks
    raw_cats = obj.get("categories", [])
    if not isinstance(raw_cats, list):
        raw_cats = []
    valid_lower = {c.lower(): c for c in categories}
    picked = []
    for p in raw_cats:
        key = str(p).strip().lower()
        if key in valid_lower and valid_lower[key] not in picked:
            picked.append(valid_lower[key])
        if len(picked) == 2:
            break

    # Validate new suggestion
    new_coll = obj.get("new_collection")
    if isinstance(new_coll, str):
        new_coll = new_coll.strip()
        if not new_coll or len(new_coll) > 40:
            new_coll = None
        if new_coll and new_coll.lower() in valid_lower:
            new_coll = None
    else:
        new_coll = None

    reasoning = obj.get("reasoning", "")
    if not isinstance(reasoning, str):
        reasoning = ""

    return {"categories": picked, "new_collection": new_coll, "reasoning": reasoning}
