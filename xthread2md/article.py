"""Render X Article bodies (Draft.js-style content state) to Markdown.

FxTwitter exposes an article's full body on the carrying post's payload as
``article.content.blocks`` + ``article.content.entityMap`` +
``article.media_entities``. This module converts that structure to Markdown
suitable for storage and RAG indexing:

- header-one/two/three  -> ``#`` / ``##`` / ``###``
- blockquote            -> ``>``
- ordered/unordered list items (with ``depth`` indentation)
- inline styles         -> ``**bold**``, ``*italic*``, ``~~strike~~``
- block data links      -> mentions, URLs, hashtags, cashtags
- MARKDOWN entities     -> fenced code blocks (already Markdown)
- MEDIA entities        -> ``![…](img)`` for images, direct link for videos
- TWEET entities        -> link to the embedded post
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

# Applied outermost-first when a segment carries several styles.
_STYLE_MARKERS = (
    ("Bold", "**"),
    ("Italic", "*"),
    ("Strikethrough", "~~"),
)

_LIST_TYPES = ("ordered-list-item", "unordered-list-item")


def render_article_content(
    content: Optional[Dict[str, Any]], media_entities: Optional[List[Dict[str, Any]]]
) -> str:
    """Convert an FxTwitter article ``content`` object to Markdown."""
    if not isinstance(content, dict):
        return ""
    blocks = content.get("blocks") or []
    entity_map = content.get("entityMap") or []
    media_entities = media_entities or []

    parts: List[Tuple[str, str]] = []  # (kind, text); kind drives joining
    for block in blocks:
        if not isinstance(block, dict):
            continue
        rendered, kind = _render_block(block, entity_map, media_entities)
        if rendered.strip():
            parts.append((kind, rendered))

    out: List[str] = []
    for i, (kind, text) in enumerate(parts):
        if i == 0:
            out.append(text)
            continue
        prev_kind = parts[i - 1][0]
        # Consecutive items of the same list stay on adjacent lines so they
        # render as one list instead of separate one-item lists.
        glue = "\n" if kind == prev_kind and kind in _LIST_TYPES else "\n\n"
        out.append(glue + text)
    return "".join(out).strip()


# -- Blocks -------------------------------------------------------------


def _render_block(
    block: Dict[str, Any], entity_map: Any, media_entities: List[Dict[str, Any]]
) -> Tuple[str, str]:
    btype = block.get("type") or "unstyled"
    text = block.get("text") or ""

    replaced = _replace_entities(text, block.get("entityRanges") or [], entity_map, media_entities)
    if btype == "atomic":
        # Atomic blocks hold media / code / embedded posts; the entity
        # replacement IS the content, so skip inline style processing.
        return replaced, "atomic"

    links = _collect_inline_links(block.get("data") or {})
    styled = _apply_inline(replaced, block.get("inlineStyleRanges") or [], links)

    if btype == "header-one":
        return "# " + styled, "header"
    if btype == "header-two":
        return "## " + styled, "header"
    if btype == "header-three":
        return "### " + styled, "header"
    if btype == "blockquote":
        quoted = "\n".join(
            ("> " + line) if line.strip() else ">" for line in styled.splitlines()
        )
        return quoted, "blockquote"
    if btype in _LIST_TYPES:
        depth = block.get("depth") or 0
        try:
            depth = max(0, int(depth))
        except (TypeError, ValueError):
            depth = 0
        marker = "1. " if btype == "ordered-list-item" else "- "
        return "  " * depth + marker + styled, btype
    return styled, "paragraph"


def _replace_entities(
    text: str,
    entity_ranges: List[Dict[str, Any]],
    entity_map: Any,
    media_entities: List[Dict[str, Any]],
) -> str:
    """Swap Draft.js entity placeholder spans for their Markdown content.

    Ranges are applied in reverse offset order so earlier offsets stay valid
    as replacements change the string length.
    """
    spans: List[Tuple[int, int, int]] = []
    for er in entity_ranges:
        try:
            spans.append((int(er["offset"]), int(er["length"]), int(er["key"])))
        except (KeyError, TypeError, ValueError):
            continue
    for offset, length, key in sorted(spans, reverse=True):
        if offset < 0 or offset > len(text):
            continue
        replacement = _entity_markdown(key, entity_map, media_entities)
        if replacement is None:
            continue
        text = text[:offset] + replacement + text[offset + length :]
    return text


def _entity_markdown(
    key: int, entity_map: Any, media_entities: List[Dict[str, Any]]
) -> Optional[str]:
    entry = _lookup_entity(entity_map, key)
    if not entry:
        return None
    etype = entry.get("type")
    data = entry.get("data") or {}

    if etype == "MEDIA":
        items = data.get("mediaItems") or []
        if not items:
            return None
        media = _find_media(media_entities, items[0].get("mediaId"))
        return _media_entity_markdown(media) if media else None

    if etype == "MARKDOWN":
        markdown = data.get("markdown") or ""
        if markdown.startswith("```"):
            return markdown  # already a fenced code block
        return "\n".join(
            ("> " + line) if line.strip() else ">" for line in markdown.splitlines()
        )

    if etype == "TWEET":
        tweet_id = data.get("tweetId")
        if tweet_id:
            return "[Embedded post](https://x.com/i/status/%s)" % tweet_id
    return None


def _lookup_entity(entity_map: Any, key: int) -> Optional[Dict[str, Any]]:
    """Find an entity by key. FxTwitter emits a list of {key, value}; the
    native Draft.js shape is an object keyed by index — accept both."""
    if isinstance(entity_map, dict):
        value = entity_map.get(str(key))
        return value if isinstance(value, dict) else None
    if isinstance(entity_map, list):
        for entry in entity_map:
            if isinstance(entry, dict) and str(entry.get("key")) == str(key):
                value = entry.get("value")
                return value if isinstance(value, dict) else None
    return None


def _find_media(
    media_entities: List[Dict[str, Any]], media_id: Any
) -> Optional[Dict[str, Any]]:
    if media_id is None:
        return None
    for media in media_entities:
        if not isinstance(media, dict):
            continue
        if str(media.get("media_id")) == str(media_id) or str(media.get("id")) == str(
            media_id
        ):
            return media
    return None


def _media_entity_markdown(media: Dict[str, Any]) -> Optional[str]:
    info = media.get("media_info") or {}
    typename = info.get("__typename")
    if typename == "ApiImage":
        url = info.get("original_img_url")
        return ("![Image](%s)" % url) if url else None
    # ApiVideo / ApiGif: keep a direct link only (videos are not archived).
    variants = info.get("variants") or (info.get("video_info") or {}).get("variants") or []
    url = _best_mp4(variants) or info.get("media_url_https") or media.get("url")
    return ("[Video](%s)" % url) if url else None


def _best_mp4(variants: List[Dict[str, Any]]) -> Optional[str]:
    best_url = None
    best_bitrate = -1
    for variant in variants:
        if not isinstance(variant, dict):
            continue
        url = variant.get("url") or ""
        if not url or ".m3u8" in url:
            continue
        try:
            bitrate = int(variant.get("bitrate") or 0)
        except (TypeError, ValueError):
            bitrate = 0
        if bitrate >= best_bitrate:
            best_bitrate = bitrate
            best_url = url
    return best_url


# -- Inline styles + links ----------------------------------------------


def _collect_inline_links(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Gather mention/URL/hashtag/cashtag spans from block data."""
    links: List[Dict[str, Any]] = []
    specs = (
        ("mentions", "https://x.com/%s", "@%s"),
        ("urls", None, None),
        ("hashtags", "https://x.com/hashtag/%s", "#%s"),
        ("cashtags", "https://x.com/search?q=$%s", "$%s"),
    )
    for field, href_tpl, text_tpl in specs:
        entries = data.get(field)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            try:
                start, end = int(entry["fromIndex"]), int(entry["toIndex"])
            except (KeyError, TypeError, ValueError):
                continue
            label = entry.get("text") or ""
            if field == "urls":
                href = label
                display = label
            else:
                href = href_tpl % label
                display = text_tpl % label
            links.append(
                {"start": start, "end": end, "href": href, "display": display}
            )
    return links


def _apply_inline(
    text: str,
    style_ranges: List[Dict[str, Any]],
    links: List[Dict[str, Any]],
) -> str:
    """Apply inline styles and links, links outermost.

    The text is cut into segments at every style/link boundary, each segment
    is wrapped in its active style markers, and consecutive segments sharing
    one link are grouped into a single ``[...](href)``.
    """
    if not text:
        return ""

    n = len(text)
    bounds = {0, n}
    norm_styles: List[Tuple[int, int, str]] = []
    for sr in style_ranges:
        style = sr.get("style")
        if not any(style == name for name, _ in _STYLE_MARKERS):
            continue
        try:
            start = max(0, int(sr.get("offset")))
            end = min(n, int(sr.get("offset")) + int(sr.get("length")))
        except (TypeError, ValueError):
            continue
        if start < end:
            norm_styles.append((start, end, style))
            bounds.update((start, end))

    norm_links: List[Dict[str, Any]] = []
    for link in links:
        start = max(0, min(link["start"], n))
        end = max(0, min(link["end"], n))
        if start < end:
            norm_links.append({**link, "start": start, "end": end})
            bounds.update((start, end))

    points = sorted(bounds)
    out: List[str] = []
    open_link: Optional[Dict[str, Any]] = None

    for i in range(len(points) - 1):
        start, end = points[i], points[i + 1]
        if start >= end:
            continue
        segment = text[start:end]
        active_styles = {
            style for (s, e, style) in norm_styles if s <= start and end <= e
        }
        active_link = next(
            (l for l in norm_links if l["start"] <= start and end <= l["end"]), None
        )

        if active_link is not open_link:
            if open_link is not None:
                out.append("](%s)" % open_link["href"])
            if active_link is not None:
                out.append("[")
            open_link = active_link

        for name, marker in _STYLE_MARKERS:
            if name in active_styles:
                segment = marker + segment + marker
        out.append(segment)

    if open_link is not None:
        out.append("](%s)" % open_link["href"])
    return "".join(out)
