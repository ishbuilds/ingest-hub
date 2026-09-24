"""rag — shared chunking + embedding + retrieval for the archive.

Covers saved_posts (Instagram reels: caption + transcript) and
social_posts (X / Threads: per-post markdown text). One retrieval
path (pgvector cosine similarity) serves the chat over everything.

Embedding provider follows the same switch as agent.llm:
  EMBEDDING_PROVIDER = openai | ollama  (defaults to LLM_PROVIDER)
  EMBEDDING_MODEL    = text-embedding-3-small (openai) / nomic-embed-text (ollama)
  EMBEDDING_DIMENSIONS = 1536  (must match the vector(1536) column in migration 005)
"""

from ig_saves_manager.rag.chunking import chunk_text
from ig_saves_manager.rag.embeddings import (
    EMBEDDING_DIMENSIONS,
    EMBEDDING_MODEL,
    EMBEDDING_PROVIDER,
    embed_query,
    embed_texts,
    is_configured,
)
from ig_saves_manager.rag.indexer import (
    index_saved_post,
    index_social_post,
    index_web_clip,
    index_pending,
    reindex_all,
)
from ig_saves_manager.rag.retrieval import retrieve

__all__ = [
    "chunk_text",
    "embed_query",
    "embed_texts",
    "EMBEDDING_DIMENSIONS",
    "EMBEDDING_MODEL",
    "EMBEDDING_PROVIDER",
    "index_pending",
    "index_saved_post",
    "index_social_post",
    "index_web_clip",
    "is_configured",
    "reindex_all",
    "retrieve",
]
