"""Thread provider backed by the FixTweet-compatible public JSON API.

No authentication is required. The provider fetches the linked post and then
walks up the ``replying_to`` parent chain, including only ancestors whose
author matches the linked post's author (case-insensitive). This enforces
the same-author self-reply contract: a cross-author reply parent stops the
walk and is not included.

Limitations:
  - Replies *below* the linked post are not discoverable with this
    unauthenticated provider. Linking a later reply reconstructs earlier
    same-author ancestors; linking the root post yields only that post.
  - The provider depends on public third-party API shapes (FixTweet /
    vxTwitter / FixUpX) that can change or rate-limit independently.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote as urlquote
from urllib.request import Request, urlopen

from .. import articles as _articles
from ..errors import FetchError, TweetNotFoundError
from ..models import Author, MediaItem, Thread, Tweet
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
_PLACEHOLDER_AUTHOR_HANDLES = {"unknown"}

_STATUS_ID_RE = re.compile(r"/status(?:es)?/(\d{5,})")


class FxTwitterProvider(ThreadProvider):
    """Fetch posts via the FixTweet / vxTwitter / FixUpX public API."""

    name = "fxtwitter"

    def fetch_thread(self, parsed: ParsedUrl, on_progress=None) -> Thread:
        """Fetch the linked post and its same-author reply-parent ancestors.

        The linked post is always included. Ancestors are followed only when
        their author matches the linked post's author (case-insensitive).
        The first cross-author parent stops the walk without being included.

        Forward discovery (replies below the linked post) is not possible
        with this unauthenticated provider; link a later reply to
        reconstruct earlier same-author parts.
        """
        chain: List[Tweet] = []
        seen: set[str] = set()
        screen = parsed.username or "i"
        status_id = parsed.status_id

        # ── Fetch the target post to establish the canonical author. ──
        seen.add(status_id)
        payload = self._fetch_status(screen, status_id)
        if _articles.has_article(payload):
            # The linked post carries an X Article: the article body is
            # the whole document, so it becomes a single-tweet thread
            # instead of walking the reply chain.
            if on_progress is not None:
                on_progress(1)
            return Thread(
                tweets=[_article_tweet_from_payload(payload, parsed)],
                source_url=parsed.canonical_url,
            )
        target_tweet = _tweet_from_payload(payload)
        chain.append(target_tweet)
        if on_progress is not None:
            on_progress(len(chain))
        target_author = _normalized_author_identity(payload)

        # ── Walk up the reply-parent chain. ──
        parent_id = payload.get("replying_to_status")
        if parent_id and target_author:
            screen = _replying_to_screen(payload) or screen
            status_id = str(parent_id)
        else:
            parent_id = None

        for _ in range(MAX_THREAD_DEPTH - 1):
            if not parent_id or status_id in seen:
                break
            seen.add(status_id)

            # Fetch the parent; on failure, stop safely without merging.
            try:
                parent_payload = self._fetch_status(screen, status_id)
            except (FetchError, TweetNotFoundError):
                break

            parent_tweet = _tweet_from_payload(parent_payload)

            # Enforce same-author membership: stop at the first cross-author
            # parent. A missing/empty screen_name also stops the walk.
            parent_author = _normalized_author_identity(parent_payload)
            if not parent_author or parent_author != target_author:
                break

            chain.append(parent_tweet)
            if on_progress is not None:
                on_progress(len(chain))

            parent_id = parent_payload.get("replying_to_status")
            if not parent_id:
                break
            screen = _replying_to_screen(parent_payload) or screen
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


def _normalized_author_identity(payload: Dict[str, Any]) -> Optional[str]:
    """Return a verified author handle for same-author checks, or None.

    Display fallbacks such as ``"unknown"`` are intentionally ignored here.
    The ancestor walk should only merge posts when both the linked target and
    the candidate parent expose a real author handle.
    """
    author = payload.get("author") or {}
    handle = author.get("screen_name")
    if not isinstance(handle, str):
        return None
    normalized = handle.strip().lower()
    if not normalized or normalized in _PLACEHOLDER_AUTHOR_HANDLES:
        return None
    return normalized

def _replying_to_screen(payload: Dict[str, Any]) -> Optional[str]:
    """Screen name of the replied-to author, or None.

    The provider usually returns ``replying_to`` as a dict with a
    ``screen_name`` key, but some responses carry it as a plain string.
    """
    parent_user = payload.get("replying_to")
    if isinstance(parent_user, dict):
        screen = parent_user.get("screen_name")
    elif isinstance(parent_user, str):
        screen = parent_user
    else:
        return None
    screen = screen.strip() if isinstance(screen, str) else ""
    return screen or None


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

    author = _author_from_payload(payload)
    media = _media_from_payload(payload)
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
    )


def _article_tweet_from_payload(payload: Dict[str, Any], parsed: ParsedUrl) -> Tweet:
    """Build the single Tweet for a post carrying an X Article.

    The article body (title, cover, Draft.js blocks) becomes the tweet's
    Markdown text with images embedded inline at their block positions;
    the images are also listed as media so API consumers and
    ``download_media`` still see them as structured items.
    """
    article = payload.get("article") or {}
    return Tweet(
        id=str(payload.get("id", "")),
        url=payload.get("url") or parsed.canonical_url,
        author=_author_from_payload(payload),
        created_at=_articles.article_created_at(article)
        or _parse_created_at(payload.get("created_at")),
        text=_articles.render_article_markdown(article),
        media=_articles.article_media_items(article),
        likes=_safe_int(payload.get("likes")),
        reposts=_safe_int(payload.get("retweets")),
        replies=_safe_int(payload.get("replies")),
        views=_safe_int(payload.get("views")),
        lang=payload.get("lang"),
    )


def _author_from_payload(payload: Dict[str, Any]) -> Author:
    author_data = payload.get("author") or {}
    verification = author_data.get("verification") or {}
    return Author(
        name=author_data.get("name") or author_data.get("screen_name") or "unknown",
        screen_name=author_data.get("screen_name") or "unknown",
        avatar_url=author_data.get("avatar_url"),
        verified=bool(verification.get("verified")),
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
