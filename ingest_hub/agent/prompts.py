"""agent.prompts — System + user message templates for the decide node.

Kept in one file so it's easy to iterate on wording without touching
graph control flow.
"""
from __future__ import annotations

SYSTEM_PROMPT = (
    "You organize saved Instagram posts into topic collections. "
    "You prefer reusing existing collections when they fit because the "
    "user curates them deliberately. You only create a new collection "
    "when none of the existing ones reasonably fit. "
    "You must use the provided tools to (1) verify a chosen existing name "
    "via lookup_collection_by_name, and (2) actually create any new collection "
    "via request_create_collection. "
    "Return your final answer as JSON only."
)


def user_prompt(*, caption: str, author: str | None, media_type: int | None,
                candidates: list[dict]) -> str:
    """Build the user message describing a single post + candidate set."""
    if candidates:
        bullet = "\n".join(
            f'- "{c["name"]}" (id={c["id"]}, slug={c.get("slug", "")})'
            for c in candidates
        )
        existing_block = (
            "Existing non-system collections (ordered by recent use):\n"
            f"{bullet}\n\n"
        )
    else:
        existing_block = (
            "There are no existing non-system collections yet.\n\n"
        )

    media_label = {1: "Photo", 2: "Reel", 8: "Carousel"}.get(media_type or 0, "Post")
    head_bits = []
    if author:
        head_bits.append(f"Author: @{author}")
    head_bits.append(f"Type: {media_label}")
    head_block = " · ".join(head_bits)

    return (
        f"{existing_block}"
        f"{head_block}\n\n"
        f"Caption:\n{caption or '(no caption)'}\n\n"
        "Pick exactly ONE collection. If an existing one fits, reuse it. "
        "If none fit, propose a new short (<=40 chars) Title Case name. "
        "Use lookup_collection_by_name to verify any existing choice before "
        "committing. Use request_create_collection to actually create a new one. "
        "When done, reply with EXACTLY this JSON shape and nothing else:\n"
        '{"collection_name": "...", "new_collection_name": null, "reasoning": "..."}'
    )


def final_answer_schema_hint() -> str:
    """Reminder string appended to the user prompt on retries so the model
    remembers the response shape after its tool-call chain."""
    return (
        '\n\nREMINDER: reply with JSON only — '
        '{"collection_name": "...", "new_collection_name": null|"...", '
        '"reasoning": "..."}'
    )
