"""Render a Thread as a clean Markdown document."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Dict, Optional

from .models import MediaItem, Thread, Tweet

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")


def _platform_label(source_url: str) -> str:
    """'Threads' for threads.com/threads.net links, 'X' otherwise."""
    host = (source_url or "").lower()
    if "threads.com" in host or "threads.net" in host:
        return "Threads"
    return "X"


def thread_to_markdown(
    thread: Thread, media_url_map: Optional[Dict[str, str]] = None
) -> str:
    """Convert a Thread into a Markdown document.

    Args:
        thread: the thread to render (root first).
        media_url_map: optional mapping of remote media URL -> local path,
            used when media was downloaded next to the document.
    """
    media_url_map = media_url_map or {}
    lines: list = []
    platform = _platform_label(thread.source_url)

    root = thread.root
    doc_title = _title_for(root)
    lines.append("# " + doc_title)
    lines.append("")
    lines.append(_byline(root, thread.source_url, platform))

    total = len(thread.tweets)
    for index, tweet in enumerate(thread.tweets, start=1):
        lines.append("")
        lines.append("---")
        lines.append("")
        if total > 1:
            lines.append("## Part %d of %d" % (index, total))
            lines.append("")
        if tweet.created_at:
            lines.append("*%s*" % _format_dt(tweet.created_at))
            lines.append("")
        if (tweet.text or "").strip():
            lines.append(tweet.text)
        elif not tweet.article:
            lines.append("_No text in this post._")
        for media in tweet.media:
            lines.append("")
            lines.append(_media_block(media, media_url_map))
        if tweet.quote:
            lines.append("")
            lines.append(_quote_block(tweet.quote, media_url_map))
        if tweet.article:
            lines.append("")
            lines.append(_article_block(tweet.article, doc_title))

    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append(
        "*Converted from %s with xthread2md · "
        "[View original](%s)*" % (platform, thread.source_url)
    )
    return "\n".join(lines).rstrip() + "\n"


def thread_title(thread: Thread) -> str:
    """A short title for a thread: first non-empty line of the root post."""
    return _title_for(thread.root)


def _title_for(tweet: Tweet) -> str:
    for line in (tweet.text or "").splitlines():
        plain = _MD_LINK_RE.sub(r"\1", line).strip()
        if plain:
            return _truncate(plain, 120)
    if tweet.article and tweet.article.title:
        return _truncate(tweet.article.title, 120)
    return "Post by @%s" % tweet.author.screen_name


def _byline(tweet: Tweet, source_url: str, platform: str = "X") -> str:
    author = tweet.author
    head = "> **%s** ([@%s](%s))" % (author.name, author.screen_name, author.profile_url)
    if tweet.created_at:
        head += " · " + _format_dt(tweet.created_at, with_time=False)
    stats = []
    if tweet.likes:
        stats.append("%s likes" % _fmt_num(tweet.likes))
    if tweet.reposts:
        stats.append("%s reposts" % _fmt_num(tweet.reposts))
    if tweet.replies:
        stats.append("%s replies" % _fmt_num(tweet.replies))
    if tweet.views:
        stats.append("%s views" % _fmt_num(tweet.views))
    tail = "> [View on %s](%s)" % (platform, source_url)
    if stats:
        tail += " · " + " · ".join(stats)
    return head + "\n" + tail


def _media_block(media: MediaItem, media_url_map: Dict[str, str]) -> str:
    url = media_url_map.get(media.url, media.url)
    thumb = media_url_map.get(media.thumbnail_url or "", media.thumbnail_url or url)
    if media.kind == "photo":
        return "![Photo](%s)" % url
    if media.kind in ("video", "gif"):
        label = "Video" if media.kind == "video" else "GIF"
        meta = _media_meta(media)
        block = "[![%s%s](%s)](%s)" % (label, meta, thumb, url)
        block += "\n\n*%s%s — [direct link](%s)*" % (label, meta, url)
        return block
    return "[Attachment](%s)" % url


def _article_block(article, doc_title: str = "") -> str:
    """Render an X Article carried by a post: heading (unless it duplicates
    the document title), the full body, and a link to the original."""
    parts = []
    if article.title and article.title != doc_title:
        parts.append("### " + article.title)
    if article.body_markdown:
        parts.append(article.body_markdown)
    elif article.preview_text:
        parts.append(article.preview_text)
    if article.url:
        parts.append("*[Read the article on X](%s)*" % article.url)
    return "\n\n".join(parts)


def _quote_block(quote: Tweet, media_url_map: Dict[str, str]) -> str:
    lines = ["> **Quoted post** by [@%s](%s)" % (quote.author.screen_name, quote.url)]
    for line in (quote.text or "_No text_").splitlines():
        lines.append("> " + line if line.strip() else ">")
    for media in quote.media:
        block = _media_block(media, media_url_map)
        for bline in block.splitlines():
            lines.append("> " + bline if bline.strip() else ">")
    return "\n".join(lines)


def _media_meta(media: MediaItem) -> str:
    bits = []
    if media.width and media.height:
        bits.append("%dx%d" % (media.width, media.height))
    if media.duration:
        bits.append("%.0fs" % media.duration)
    return (" (%s)" % ", ".join(bits)) if bits else ""


def _format_dt(dt: datetime, with_time: bool = True) -> str:
    date = dt.strftime("%b %d, %Y").replace(" 0", " ")
    if not with_time:
        return date
    time = dt.strftime("%I:%M %p").lstrip("0")
    tz = dt.strftime("%Z") or "UTC"
    return "%s, %s %s" % (date, time, tz)


def _fmt_num(n: int) -> str:
    return "%s" % f"{n:,}"


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"
