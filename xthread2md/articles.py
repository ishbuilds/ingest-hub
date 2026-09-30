"""X Articles: render an article's Draft.js content blocks to Markdown.

X's long-form Articles ride along on a post's FxEmbed payload as
``tweet["article"]``: ``title``, ``cover_media``, ``created_at`` and
``content`` holding Draft.js ``blocks`` plus an ``entityMap``. This module
turns that structure into Markdown — headings, quotes, lists, bold/italic,
links, inline images, dividers and embedded posts — so articles flow
through the same Thread/Tweet/Markdown pipeline as everything else.

Standard library only.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from .models import MediaItem

# Draft.js inline style names seen in article exports -> Markdown markers.
_STYLE_MARKERS = (
    ("Bold", "**"),
    ("Italic", "*"),
    ("Code", "`"),
)

_BLOCKQUOTE_PREFIX = "> "


def has_article(payload: Dict[str, Any]) -> bool:
    """True when a FxEmbed tweet payload carries a non-empty article body."""
    article = payload.get("article") or {}
    content = article.get("content") or {}
    return bool(content.get("blocks"))


def render_article_markdown(article: Dict[str, Any]) -> str:
    """Render an article dict (``tweet["article"]``) to Markdown.

    The first line is the plain-text title (so :func:`thread_to_markdown`
    picks it up as the document title, the same convention as tweet text),
    followed by the cover image and the body blocks.
    """
    lines: List[str] = []
    title = (article.get("title") or "").strip()
    if title:
        lines.append(title)
        lines.append("")
    cover_url = _cover_image_url(article)
    if cover_url:
        lines.append("![Cover](%s)" % cover_url)
        lines.append("")
    content = article.get("content") or {}
    blocks = content.get("blocks") or []
    entities = _entity_map(content.get("entityMap"))
    media_by_id = _media_url_map(article.get("media_entities"))
    body = _render_blocks(blocks, entities, media_by_id)
    if body:
        lines.append(body)
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def article_media_items(article: Dict[str, Any]) -> List[MediaItem]:
    """Cover + inline article images as MediaItems, in document order.

    The images are also embedded inline in the rendered Markdown at their
    atomic-block positions; this list exists so API consumers and
    :func:`download_media` still see them as structured media.
    """
    items: List[MediaItem] = []
    seen = set()

    def add(url: Optional[str]) -> None:
        if url and url not in seen:
            seen.add(url)
            kind = "video" if url.split("?")[0].lower().endswith(".mp4") else "photo"
            items.append(MediaItem(kind=kind, url=url, thumbnail_url=url))

    add(_cover_image_url(article))
    content = article.get("content") or {}
    blocks = content.get("blocks") or []
    entities = _entity_map(content.get("entityMap"))
    media_by_id = _media_url_map(article.get("media_entities"))
    for block in blocks:
        if (block.get("type") or "") != "atomic":
            continue
        entity = _first_entity(block, entities)
        if entity and entity.get("type") == "MEDIA":
            for item in (entity.get("data") or {}).get("mediaItems") or []:
                add(media_by_id.get(str(item.get("mediaId"))))
    return items


def article_created_at(article: Dict[str, Any]) -> Optional[datetime]:
    """Parse the article's ISO-8601 ``created_at`` (``modified_at`` fallback)."""
    raw = article.get("created_at") or article.get("modified_at")
    if not raw:
        return None
    text = str(raw).strip()
    try:
        # Python 3.11+ understands the trailing "Z".
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text[: len(fmt)], fmt)
        except ValueError:
            continue
    return None


# -- Blocks ---------------------------------------------------------------


def _render_blocks(
    blocks: List[Dict[str, Any]],
    entities: Dict[str, Dict[str, Any]],
    media_by_id: Dict[str, str],
) -> str:
    rendered: List[str] = []
    for block in blocks:
        chunk = _render_block(block, entities, media_by_id)
        if chunk:
            rendered.append(chunk)
        elif (block.get("type") or "unstyled") == "unstyled":
            rendered.append("")  # blank paragraph = vertical breathing room
    return "\n\n".join(rendered)


def _render_block(
    block: Dict[str, Any],
    entities: Dict[str, Dict[str, Any]],
    media_by_id: Dict[str, str],
) -> str:
    btype = block.get("type") or "unstyled"
    if btype == "atomic":
        return _render_atomic(block, entities, media_by_id)
    text = _render_inline(block, entities, media_by_id)
    if btype == "unstyled":
        return text
    if btype == "header-one":
        return "## " + text if text else ""
    if btype == "header-two":
        return "### " + text if text else ""
    if btype.startswith("header-"):
        return "#### " + text if text else ""
    if btype == "blockquote":
        if not text:
            return ""
        return "\n".join(
            (_BLOCKQUOTE_PREFIX + line) if line.strip() else ">"
            for line in text.splitlines()
        )
    if btype == "ordered-list-item":
        return "%s1. %s" % (_indent(block), text) if text else ""
    if btype == "unordered-list-item":
        return "%s- %s" % (_indent(block), text) if text else ""
    if btype == "code-block":
        raw = block.get("text") or ""
        return "```\n%s\n```" % raw if raw.strip() else ""
    # Unknown block type: keep the text, drop the semantics.
    return text


def _indent(block: Dict[str, Any]) -> str:
    try:
        depth = int((block.get("data") or {}).get("depth") or 0)
    except (TypeError, ValueError):
        depth = 0
    return "  " * max(0, min(depth, 6))


def _render_atomic(
    block: Dict[str, Any],
    entities: Dict[str, Dict[str, Any]],
    media_by_id: Dict[str, str],
) -> str:
    entity = _first_entity(block, entities)
    if not entity:
        return ""
    etype = entity.get("type") or ""
    data = entity.get("data") or {}
    if etype == "MEDIA":
        lines = []
        for item in data.get("mediaItems") or []:
            url = media_by_id.get(str(item.get("mediaId")))
            if url:
                lines.append("![Image](%s)" % url)
        return "\n\n".join(lines)
    if etype == "DIVIDER":
        return "---"
    if etype == "TWEET":
        tweet_id = data.get("tweetId")
        if tweet_id:
            return "[Embedded X post](https://x.com/i/status/%s)" % tweet_id
        return ""
    if etype == "LINK":
        url = data.get("url") or ""
        return "[%s](%s)" % (url, url) if url else ""
    return ""


# -- Inline text ----------------------------------------------------------


def _render_inline(
    block: Dict[str, Any],
    entities: Dict[str, Dict[str, Any]],
    media_by_id: Dict[str, str],
) -> str:
    """Apply entityRanges (links, embeds) and inlineStyleRanges (bold/italic)
    to a block's text, producing Markdown.

    The text is split into segments at every range boundary; each segment
    is emitted with the markers of the styles/entities covering it.
    """
    text = block.get("text") or ""
    if not text:
        return ""
    length = len(text)
    spans: List[Tuple[int, int, str, Any]] = []  # (start, end, kind, payload)

    for er in block.get("entityRanges") or []:
        try:
            start, span_len = int(er.get("offset") or 0), int(er.get("length") or 0)
        except (TypeError, ValueError):
            continue
        end = min(length, start + max(0, span_len))
        start = max(0, min(length, start))
        if end <= start:
            continue
        entity = entities.get(str(er.get("key")))
        if entity:
            spans.append((start, end, "entity", entity))

    for sr in block.get("inlineStyleRanges") or []:
        try:
            start, span_len = int(sr.get("offset") or 0), int(sr.get("length") or 0)
        except (TypeError, ValueError):
            continue
        end = min(length, start + max(0, span_len))
        start = max(0, min(length, start))
        if end <= start:
            continue
        style = sr.get("style")
        if style:
            spans.append((start, end, "style", style))

    if not spans:
        return text

    boundaries = {0, length}
    for start, end, _, _ in spans:
        boundaries.add(start)
        boundaries.add(end)
    cuts = sorted(boundaries)

    out: List[str] = []
    for left, right in zip(cuts, cuts[1:]):
        segment = text[left:right]
        if not segment:
            continue
        mid = (left + right) / 2
        link_url: Optional[str] = None
        replacement: Optional[str] = None
        markers: List[str] = []
        for start, end, kind, payload in spans:
            if not (start <= mid < end):
                continue
            if kind == "entity":
                etype = payload.get("type") or ""
                data = payload.get("data") or {}
                if etype == "LINK" and link_url is None:
                    link_url = data.get("url")
                elif etype == "MEDIA" and replacement is None:
                    # Inline media entity inside a text block (rare).
                    urls = [
                        media_by_id.get(str(i.get("mediaId")))
                        for i in data.get("mediaItems") or []
                    ]
                    urls = [u for u in urls if u]
                    if urls:
                        replacement = "\n\n".join("![Image](%s)" % u for u in urls)
                elif etype == "TWEET" and replacement is None:
                    tid = data.get("tweetId")
                    if tid:
                        replacement = "[Embedded X post](https://x.com/i/status/%s)" % tid
                # TWEMOJI/DIVIDER/unknown: keep the original characters.
            else:  # style
                for name, marker in _STYLE_MARKERS:
                    if payload == name and marker not in markers:
                        markers.append(marker)
        if replacement is not None:
            out.append(replacement)
            continue
        for marker in markers:
            segment = marker + segment + marker
        if link_url:
            segment = "[%s](%s)" % (segment, link_url)
        out.append(segment)
    return "".join(out)


# -- Entity / media lookup -------------------------------------------------


def _entity_map(raw: Any) -> Dict[str, Dict[str, Any]]:
    """Normalize the entityMap (a list of {key, value}) into key -> value."""
    entities: Dict[str, Dict[str, Any]] = {}
    if isinstance(raw, dict):  # tolerate the classic Draft.js dict shape too
        for key, value in raw.items():
            entities[str(key)] = value if isinstance(value, dict) else {}
        return entities
    for entry in raw or []:
        if isinstance(entry, dict) and "key" in entry:
            value = entry.get("value")
            entities[str(entry["key"])] = value if isinstance(value, dict) else {}
    return entities


def _first_entity(
    block: Dict[str, Any], entities: Dict[str, Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    ranges = block.get("entityRanges") or []
    if not ranges:
        return None
    return entities.get(str(ranges[0].get("key")))


def _media_url_map(media_entities: Any) -> Dict[str, str]:
    """Map numeric mediaId -> best image URL from the article's media_entities."""
    mapping: Dict[str, str] = {}
    for entry in media_entities or []:
        if not isinstance(entry, dict):
            continue
        media_id = entry.get("media_id") or entry.get("id")
        url = _image_url_from_info(entry.get("media_info") or {})
        if media_id and url:
            mapping[str(media_id)] = url
    return mapping


def _image_url_from_info(info: Dict[str, Any]) -> Optional[str]:
    url = info.get("original_img_url")
    if url:
        return url
    # Video-typed media: pick the best mp4 variant.
    variants = info.get("variants") or (info.get("video_info") or {}).get("variants") or []
    best_url, best_bitrate = None, -1
    for variant in variants:
        vurl = variant.get("url") or ""
        if not vurl.split("?")[0].lower().endswith(".mp4"):
            continue
        try:
            bitrate = int(variant.get("bitrate") or 0)
        except (TypeError, ValueError):
            bitrate = 0
        if bitrate >= best_bitrate:
            best_bitrate, best_url = bitrate, vurl
    return best_url


def _cover_image_url(article: Dict[str, Any]) -> Optional[str]:
    cover = article.get("cover_media") or article.get("cover") or {}
    return _image_url_from_info(cover.get("media_info") or {})
