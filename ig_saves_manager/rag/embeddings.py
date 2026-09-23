"""Provider-switched text embeddings.

Mirrors agent.llm's provider switch so the same .env drives both the
classifier chat model and the embedding model. Defaults to OpenAI
text-embedding-3-small (1536 dims), which matches the vector(1536)
column in migration 005. Ollama is supported with a 1536-dim model
(change EMBEDDING_DIMENSIONS + the migration column together if you
use a different-dimension model).
"""
from __future__ import annotations

import os

from dotenv import load_dotenv

load_dotenv(override=True)

from ig_saves_manager.agent.llm import (
    LLM_PROVIDER,
    OPENAI_API_KEY,
    OPENAI_BASE_URL,
    OLLAMA_HOST,
)

EMBEDDING_PROVIDER = (
    os.environ.get("EMBEDDING_PROVIDER", "").strip().lower() or LLM_PROVIDER or "openai"
)
EMBEDDING_MODEL = os.environ.get("EMBEDDING_MODEL", "").strip() or (
    "text-embedding-3-small" if EMBEDDING_PROVIDER == "openai" else "nomic-embed-text"
)
EMBEDDING_DIMENSIONS = int(os.environ.get("EMBEDDING_DIMENSIONS", "1536"))

# Embeddings can use a different endpoint than the chat classifier (e.g. the
# classifier on Azure, embeddings on OpenRouter). Defaults to the chat
# endpoint's creds so a single-provider setup still works without extra config.
EMBEDDING_BASE_URL = (
    os.environ.get("EMBEDDING_BASE_URL", "").strip() or OPENAI_BASE_URL
)
EMBEDDING_API_KEY = (
    os.environ.get("EMBEDDING_API_KEY", "").strip() or OPENAI_API_KEY
)


def _openai_embeddings():
    from langchain_openai import OpenAIEmbeddings

    return OpenAIEmbeddings(
        model=EMBEDDING_MODEL,
        api_key=EMBEDDING_API_KEY,
        base_url=EMBEDDING_BASE_URL,
        # text-embedding-3-* supports dimension truncation; keep it explicit.
        dimensions=EMBEDDING_DIMENSIONS,
    )


def _ollama_embeddings():
    from langchain_ollama import OllamaEmbeddings

    return OllamaEmbeddings(model=EMBEDDING_MODEL, base_url=OLLAMA_HOST)


def _get_embeddings():
    if EMBEDDING_PROVIDER == "openai":
        if not EMBEDDING_API_KEY:
            return None
        return _openai_embeddings()
    if EMBEDDING_PROVIDER == "ollama":
        return _ollama_embeddings()
    if EMBEDDING_PROVIDER == "azure":
        # Azure OpenAI / Azure AI Foundry embeddings. Supports a separate
        # deployment/resource from the chat classifier via EMBEDDING_AZURE_*;
        # falls back to the chat AZURE_OPENAI_* values when unset.
        deploy = os.environ.get("EMBEDDING_AZURE_DEPLOYMENT", "").strip()
        if not deploy:
            return None
        from ig_saves_manager.agent.llm import (
            AZURE_OPENAI_API_KEY,
            AZURE_OPENAI_ENDPOINT,
            AZURE_OPENAI_API_VERSION,
        )
        endpoint = (
            os.environ.get("EMBEDDING_AZURE_ENDPOINT", "").strip()
            or AZURE_OPENAI_ENDPOINT
        )
        api_key = (
            os.environ.get("EMBEDDING_AZURE_API_KEY", "").strip()
            or AZURE_OPENAI_API_KEY
        )
        api_version = (
            os.environ.get("EMBEDDING_AZURE_API_VERSION", "").strip()
            or AZURE_OPENAI_API_VERSION
        )
        if not (api_key and endpoint):
            return None
        from langchain_openai import AzureOpenAIEmbeddings
        return AzureOpenAIEmbeddings(
            azure_deployment=deploy,
            azure_endpoint=endpoint,
            api_key=api_key,
            api_version=api_version,
            dimensions=EMBEDDING_DIMENSIONS,
        )
    return None


def is_configured() -> bool:
    try:
        return _get_embeddings() is not None
    except Exception:
        return False


def embed_texts(texts: list[str]) -> list[list[float]]:
    """Embed a batch of texts. Returns one vector per input, in order."""
    if not texts:
        return []
    emb = _get_embeddings()
    if emb is None:
        raise RuntimeError(
            "Embeddings not configured — set EMBEDDING_PROVIDER / OPENAI_API_KEY "
            "(or run Ollama with a matching-dimension model)."
        )
    vectors = emb.embed_documents(texts)
    return [list(v) for v in vectors]


def embed_query(text: str) -> list[float]:
    """Embed a single query string for similarity search."""
    emb = _get_embeddings()
    if emb is None:
        raise RuntimeError(
            "Embeddings not configured — set EMBEDDING_PROVIDER / OPENAI_API_KEY "
            "(or run Ollama with a matching-dimension model)."
        )
    return list(emb.embed_query(text))
