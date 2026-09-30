"""Naive character-based chunking with overlap.

Good enough for short-form social posts and reel captions/transcripts.
Each chunk stays under ``max_chars`` and consecutive chunks overlap by
``overlap`` characters so sentences split across a boundary still
retrieve together.
"""
from __future__ import annotations

import re

_WS_RE = re.compile(r"\s+")


def chunk_text(text: str, *, max_chars: int = 1000, overlap: int = 150) -> list[str]:
    """Split ``text`` into overlapping chunks.

    Whitespace is collapsed and the text is stripped first. Returns an
    empty list for blank input.
    """
    if not text:
        return []
    cleaned = _WS_RE.sub(" ", text).strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    chunks: list[str] = []
    step = max(max_chars - overlap, 1)
    start = 0
    while start < len(cleaned):
        end = min(start + max_chars, len(cleaned))
        chunk = cleaned[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= len(cleaned):
            break
        start += step
    return chunks
