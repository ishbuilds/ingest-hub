"""Thread provider backed by the FixTweet-compatible public JSON API.

No authentication is required. The provider fetches the target post and then
walks up the ``replying_to`` chain, so multi-part threads (replies to self)
are returned root-first.

Note: replies *below* a post (the rest of a thread when you link the first
post) are not available without an authenticated API, so only the ancestors
of the linked post are included.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote as urlquote
from urllib.request import Request, urlopen

from ..article import render_article_content
from ..errors import FetchError, TweetNotFoundError
from ..models import Article, Author, MediaItem, Thread, Tweet
from ..urls import ParsedUrl
from .base import ThreadProvider

API_HOSTS = (
    "https://api.fxtwitter.com",
    "https://api.vxtwitter.com",
    "https://api.fixupx.com",
)
MAX_THREAD_DEPTH = 25
_USER_AGENT = "xthread2md/0.1"
# Per-host timeout. A healthy provider answers in under a second; 8s is
# plenty and keeps a long thread's worst case reasonable (each post tries
# up to 3 hosts, so one post costs at most ~24s even if hosts hang).
_TIMEOUT = 8

_STATUS_ID_RE = re.compile(r"/status(?:es)?/(\d{5,})")


class FxTwitterProvider(ThreadProvider):
    """Fetch posts via the FixTweet / vxTwitter / FixUpX public API."""

    name = "fxtwitter"

    def fetch_thread(self, parsed: ParsedUrl, on_progress=None) -> Thread:
        chain: List[Tweet] = []
        seen = set()
        screen = parsed.username or "i"
        status_id = parsed.status_id

        for _ in range(MAX_THREAD_DEPTH):
            if status_id in seen:
                break
            seen.add(status_id)
            payload = self._fetch_status(screen, status_id)
            chain.append(_tweet_from_payload(payload))
            if on_progress is not None:
                on_progress(len(chain))
            parent_id = payload.get("replying_to_status")
            if not parent_id:
                break
            parent_user = payload.get("replying_to") or {}
            screen = parent_user.get("screen_name") or screen
            status_id = str(parent_id)

        chain.reverse()
        return Thread(tweets=chain, source_url=parsed.canonical_url)

    # -- HTTP -----------------------------------------------------------

    def _fetch_status(self, screen_name: str, status_id: str) -> Dict[str, Any]:
        path = "%s/status/%s" % (urlquote(screen_name), status_id)
        last_error: Optional[Exception] = None
        for host in API_HOSTS:
            try:
                data = _get_json(host + "/" + path)
            except TweetNotFoundError:
                raise
            except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as exc:
                last_error = exc
                continue
            code = data.get("code", 200)
            if code == 200 and data.get("tweet"):
                return data["tweet"]
            if code == 404:
                raise TweetNotFoundError(
                    "Post %s not found (deleted, private, or invalid id)." % status_id
                )
            last_error = FetchError(
                "Provider %s returned code %s: %s"
                % (host, code, data.get("message", "unknown error"))
            )
        raise FetchError("Could not fetch post %s: %s" % (status_id, last_error))


def _get_json(url: str) -> Dict[str, Any]:
    req = Request(
        url,
        headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
    )
    try:
        with urlopen(req, timeout=_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except HTTPError as exc:
        if exc.code == 404:
            raise TweetNotFoundError("Post not found (HTTP 404).")
        raise


# -- Parsing ------------------------------------------------------------


def _tweet_from_payload(payload: Dict[str, Any], _depth: int = 0) -> Tweet:
    raw = payload.get("raw_text") or {}
    quote_payload = payload.get("quote") if _depth == 0 else None
    quote_url = (quote_payload or {}).get("url")

    if raw.get("text"):
        text = _render_rich_text(raw, quote_url=quote_url)
    else:
        text = _strip_media_placeholders(
            payload.get("text") or "", payload.get("url") or ""
        )

    author_data = payload.get("author") or {}
    verification = author_data.get("verification") or {}
    author = Author(
        name=author_data.get("name") or author_data.get("screen_name") or "unknown",
        screen_name=author_data.get("screen_name") or "unknown",
        avatar_url=author_data.get("avatar_url"),
        verified=bool(verification.get("verified")),
    )
    article = _article_from_payload(payload.get("article"))
    if article and re.fullmatch(r"https?://\S+", (text or "").strip()):
        # Article posts carry only the article's t.co redirect as their
        # text; the article block renders the real content, so drop the
        # bare link to keep titles and documents clean.
        text = ""
    media = _media_from_payload(payload)
    if article and article.cover_image_url:
        # Surface the cover as a regular photo so it renders in the media
        # section and gets archived by the media worker.
        if all(m.url != article.cover_image_url for m in media):
            media.append(
                MediaItem(
                    kind="photo",
                    url=article.cover_image_url,
                    thumbnail_url=article.cover_image_url,
                )
            )
    return Tweet(
        id=str(payload.get("id", "")),
        url=payload.get("url") or "",
        author=author,
        created_at=_parse_created_at(payload.get("created_at")),
        text=text,
        media=media,
        likes=_safe_int(payload.get("likes")),
        reposts=_safe_int(payload.get("retweets")),
        replies=_safe_int(payload.get("replies")),
        views=_safe_int(payload.get("views")),
        lang=payload.get("lang"),
        quote=_tweet_from_payload(quote_payload, _depth + 1) if quote_payload else None,
        article=article,
    )


def _article_from_payload(data: Any) -> Optional[Article]:
    """Parse the FxTwitter ``article`` object attached to a post payload.

    Only present when the post carries a long-form X Article. ``content``
    holds the Draft.js-style body (``content_state`` on some payloads).
    """
    if not isinstance(data, dict):
        return None
    article_id = str(data.get("id") or "")
    title = data.get("title") or ""
    content = data.get("content") or data.get("content_state") or {}
    body = render_article_content(content, data.get("media_entities") or [])
    if not article_id or not (title or body):
        return None
    cover = data.get("cover_media") or data.get("cover_media_results") or {}
    cover_url = (cover.get("media_info") or {}).get("original_img_url")
    return Article(
        id=article_id,
        title=title,
        preview_text=data.get("preview_text"),
        created_at=data.get("created_at"),
        cover_image_url=cover_url,
        body_markdown=body,
    )


def _render_rich_text(raw: Dict[str, Any], quote_url: Optional[str] = None) -> str:
    """Apply facets (mentions, URLs, media) to the raw text, producing Markdown.

    Facet indices from the provider are occasionally off by a character or
    point at the wrong span, so each facet is located by its literal text
    (the t.co URL, @handle, #tag) rather than trusted blindly. Media
    placeholders are removed here; the media themselves are rendered
    separately by the Markdown builder.
    """
    text = raw.get("text") or ""
    facets = raw.get("facets") or []
    edits: List[tuple] = []

    for facet in facets:
        ftype = facet.get("type")
        original = facet.get("original") or ""
        if ftype == "mention":
            handle = original.lstrip("@")
            if not handle:
                continue
            needle = "@" + handle
            replacement = "[@%s](https://x.com/%s)" % (handle, handle)
        elif ftype == "hashtag":
            tag = original.lstrip("#")
            if not tag:
                continue
            needle = "#" + tag
            replacement = "[#%s](https://x.com/hashtag/%s)" % (tag, urlquote(tag))
        elif ftype == "url":
            needle = original
            target = facet.get("replacement") or original
            if not target:
                continue
            if quote_url and _status_ids_match(target, quote_url):
                replacement = ""  # quote is rendered as its own block
            else:
                display = facet.get("display") or _shorten_display(target)
                replacement = "[%s](%s)" % (display, target)
        elif ftype == "media":
            needle = original
            replacement = ""
        else:
            continue  # bold/italic and unknown facets are cosmetic; skip
        span = _locate_span(text, facet, needle, ftype)
        if span is None:
            continue
        edits.append((span[0], span[1], replacement))

    # Drop overlapping edits (keep the earliest, widest one).
    edits.sort(key=lambda e: (e[0], -(e[1] - e[0])))
    accepted: List[tuple] = []
    last_end = -1
    for start, end, replacement in edits:
        if start < last_end:
            continue
        accepted.append((start, end, replacement))
        last_end = end

    for start, end, replacement in sorted(accepted, reverse=True):
        text = text[:start] + replacement + text[end:]

    text = re.sub(r"[ \t]+", " ", text)  # tidy stray spaces left by removals
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _locate_span(
    text: str, facet: Dict[str, Any], needle: str, kind: str
) -> Optional[tuple]:
    """Find where a facet applies. Trusts the index hint only when it matches
    the literal needle; otherwise searches for the needle in the text."""
    try:
        start, end = facet["indices"]
        start, end = int(start), int(end)
        if 0 <= start < end <= len(text):
            sliver = text[start:end]
            if needle and sliver == needle:
                return (start, end)
            if not needle and kind in ("url", "media") and sliver.startswith("http"):
                return (start, end)
    except (KeyError, TypeError, ValueError):
        pass
    if needle:
        index = text.find(needle)
        if index != -1:
            return (index, index + len(needle))
    return None


def _strip_media_placeholders(text: str, tweet_url: str) -> str:
    """Fallback for payloads without facets: drop the tweet's own media links."""
    if tweet_url:
        base = re.escape(tweet_url.rstrip("/"))
        text = re.sub(r"%s/(photo|video)/\d+" % base, "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _media_from_payload(payload: Dict[str, Any]) -> List[MediaItem]:
    items: List[MediaItem] = []
    media = payload.get("media") or {}
    for entry in media.get("all") or []:
        kind = (entry.get("type") or "photo").lower()
        if kind == "photo":
            url = entry.get("url") or ""
            items.append(
                MediaItem(
                    kind="photo",
                    url=url,
                    thumbnail_url=url,
                    width=_safe_int(entry.get("width")),
                    height=_safe_int(entry.get("height")),
                )
            )
        elif kind in ("video", "gif", "animated_gif"):
            mp4 = _best_mp4(entry.get("formats") or entry.get("variants") or [])
            items.append(
                MediaItem(
                    kind="video" if kind == "video" else "gif",
                    url=mp4 or entry.get("url") or "",
                    thumbnail_url=entry.get("thumbnail_url"),
                    width=_safe_int(entry.get("width")),
                    height=_safe_int(entry.get("height")),
                    duration=_safe_float(entry.get("duration")),
                )
            )
        else:
            items.append(
                MediaItem(
                    kind="other",
                    url=entry.get("url") or "",
                    thumbnail_url=entry.get("thumbnail_url"),
                )
            )
    # Dedupe by URL while keeping order.
    seen = set()
    unique: List[MediaItem] = []
    for item in items:
        if item.url and item.url not in seen:
            seen.add(item.url)
            unique.append(item)
    return unique


def _best_mp4(variants: List[Dict[str, Any]]) -> Optional[str]:
    best_url = None
    best_bitrate = -1
    for variant in variants:
        url = variant.get("url") or ""
        content_type = (variant.get("content_type") or "").lower()
        container = (variant.get("container") or "").lower()
        is_mp4 = (
            content_type == "video/mp4"
            or container == "mp4"
            or url.split("?")[0].lower().endswith(".mp4")
        )
        if not is_mp4 or not url:
            continue
        bitrate = _safe_int(variant.get("bitrate"))
        if bitrate >= best_bitrate:
            best_bitrate = bitrate
            best_url = url
    return best_url


def _parse_created_at(value: Any) -> Optional[datetime]:
    if not value:
        return None
    text = " ".join(str(value).split())
    for fmt in ("%a %b %d %H:%M:%S %z %Y", "%a %b %d %H:%M:%S %Y"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _status_ids_match(url_a: str, url_b: str) -> bool:
    ma = _STATUS_ID_RE.search(url_a or "")
    mb = _STATUS_ID_RE.search(url_b or "")
    return bool(ma and mb and ma.group(1) == mb.group(1))


def _shorten_display(url: str, limit: int = 60) -> str:
    display = re.sub(r"^https?://(www\.)?", "", url).rstrip("/")
    if len(display) > limit:
        display = display[: limit - 1] + "…"
    return display


def _safe_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _safe_float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
