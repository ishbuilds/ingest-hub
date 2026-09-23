"""Thread provider for Threads (threads.com / threads.net).

No login or API key is required. The provider fetches the public post page
with a browser-like TLS fingerprint (via ``curl_cffi`` -- ``pip install
xthread2md[threads]``) and extracts the post data Threads embeds in the page
as Relay-prefetched JSON queries:

- ``BarcelonaPostPageTargetQuery`` -- the linked post itself
- ``BarcelonaPostPageUpwardQuery`` -- ancestors above the post (reply chains)
- ``BarcelonaPostPageDownwardQuery`` -- the author's own continuation posts
  (self-thread) below the post

Supported URL forms:
    https://www.threads.com/@user/post/<shortcode>
    https://www.threads.net/@user/post/<shortcode>
    https://www.threads.com/t/<shortcode>        (resolves via redirect)
    https://www.threads.com/share/<code>         (resolves via redirect)

Replies from *other* users below the post are not included.
"""
from __future__ import annotations

import html as html_module
import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from ..errors import FetchError, TweetNotFoundError
from ..models import Author, MediaItem, Thread, Tweet
from ..threads_urls import ParsedThreadsUrl, parse_threads_url
from .base import ThreadProvider

_TIMEOUT = 20
_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)

# <script type="application/json"> ... </script>  (Relay-prefetched queries)
_JSON_SCRIPT_RE = re.compile(
    r'<script type="application/json"[^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
# <script type="application/ld+json"> ... </script>  (fallback metadata)
_LDJSON_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)

_MENTION_RE = re.compile(r"(?<![\w/])@([A-Za-z0-9_.]{1,30})")
_URL_RE = re.compile(r"https?://[^\s<>\")\]]+")


class ThreadsProvider(ThreadProvider):
    """Fetch Threads posts from public page data. No authentication needed."""

    name = "threads"

    def fetch_thread(self, parsed: ParsedThreadsUrl, on_progress=None) -> Thread:
        final_url, html = self._fetch_post_page(parsed)
        queries = _extract_relay_queries(html)
        target = (queries.get("BarcelonaPostPageTargetQuery") or {}).get("media")
        if not target and not _post_from_ldjson(html, final_url):
            # Transient bot-wall/rate-limit pages carry no post data; retry
            # once after a short pause before giving up.
            import time

            time.sleep(2)
            final_url, html = self._fetch_post_page(parsed)
            queries = _extract_relay_queries(html)
            target = (queries.get("BarcelonaPostPageTargetQuery") or {}).get("media")

        posts: List[Dict[str, Any]] = []
        if target and not target.get("is_post_unavailable"):
            target_post = _normalize_post(target)
            seen_pks = {target_post["pk"]}

            # Ancestors above the linked post (when it is a reply).
            upward = (queries.get("BarcelonaPostPageUpwardQuery") or {}).get("media") or {}
            ancestors = [
                p for p in _edge_posts(upward, "containing_thread")
                if p["pk"] not in seen_pks
            ]
            ancestors.sort(key=lambda p: p.get("taken_at") or 0)
            for anc in ancestors:
                seen_pks.add(anc["pk"])

            # The author's own continuation posts below the linked post.
            downward = (queries.get("BarcelonaPostPageDownwardQuery") or {}).get("media") or {}
            continuations = [
                p for p in _edge_posts(downward, "self_thread")
                if p["pk"] not in seen_pks
            ]
            for cont in continuations:
                seen_pks.add(cont["pk"])

            posts = ancestors + [target_post] + continuations
        else:
            # Last resort: JSON-LD metadata (text/author/date/image only).
            fallback = _post_from_ldjson(html, final_url)
            if fallback is not None:
                posts = [fallback]

        if not posts:
            raise TweetNotFoundError(
                "Threads post not found (deleted, private, or invalid link)."
            )

        tweets = []
        for post in posts:
            tweets.append(_tweet_from_post(post))
            if on_progress is not None:
                on_progress(len(tweets))
        source = posts[0].get("url") or final_url
        return Thread(tweets=tweets, source_url=source)

    # -- HTTP -----------------------------------------------------------

    def _fetch_post_page(self, parsed: ParsedThreadsUrl) -> Tuple[str, str]:
        """Return (final_url, html).

        ``/share/`` and ``/t/`` links are fetched as-is; the redirect to the
        canonical ``/@user/post/<shortcode>`` page is followed automatically.
        """
        try:
            from curl_cffi import requests as curl_requests
        except ImportError:
            raise FetchError(
                "Fetching Threads posts needs the 'threads' extra "
                "(browser-like TLS): pip install xthread2md[threads]"
            )
        try:
            resp = curl_requests.get(
                parsed.canonical_url,
                impersonate="chrome124",
                headers={
                    "User-Agent": _USER_AGENT,
                    "Accept-Language": "en-US,en;q=0.9",
                    "Accept": "text/html,application/xhtml+xml",
                },
                timeout=_TIMEOUT,
            )
        except Exception as exc:
            raise FetchError("Could not reach threads.com: %s" % exc)
        if resp.status_code == 404:
            raise TweetNotFoundError("Threads post not found (HTTP 404).")
        if resp.status_code == 429:
            raise FetchError("Threads is rate-limiting requests (HTTP 429). Try again later.")
        if resp.status_code >= 400:
            raise FetchError("Threads request failed (HTTP %s)." % resp.status_code)
        final = urlparse(resp.url)
        if final.netloc and "threads." not in final.netloc:
            raise FetchError("Unexpected redirect target: %s" % resp.url)
        return resp.url, resp.text


# -- Relay query extraction ----------------------------------------------

def _extract_relay_queries(html: str) -> Dict[str, Dict[str, Any]]:
    """Map Relay-prefetched query name -> its ``data`` payload."""
    queries: Dict[str, Dict[str, Any]] = {}
    for block in _JSON_SCRIPT_RE.findall(html):
        try:
            data = json.loads(block)
        except (json.JSONDecodeError, ValueError):
            continue
        _walk_relay(data, queries)
    return queries


def _walk_relay(node: Any, queries: Dict[str, Dict[str, Any]]) -> None:
    if isinstance(node, list):
        if node and node[0] == "RelayPrefetchedStreamCache":
            try:
                preloader = node[3][0]
                payload = node[3][1]["__bbox"]["result"]["data"]
            except (KeyError, IndexError, TypeError):
                return
            name = preloader.split("RelayPreloader")[0]
            if name.startswith("adp_"):
                name = name[4:]
            if isinstance(payload, dict):
                queries.setdefault(name, payload)
            return
        for item in node:
            _walk_relay(item, queries)
    elif isinstance(node, dict):
        for value in node.values():
            _walk_relay(value, queries)


def _edge_posts(media: Dict[str, Any], container: str) -> List[Dict[str, Any]]:
    """Full post dicts from a Relay connection (self_thread/containing_thread)."""
    info = (media or {}).get("text_post_app_info") or {}
    thread = info.get(container) or {}
    posts = thread.get("posts") or {}
    edges = posts.get("edges") or []
    out = []
    for edge in edges:
        node = (edge or {}).get("node")
        if not isinstance(node, dict):
            continue
        post = _normalize_post(node)
        # Skip placeholder nodes without any usable content.
        if post["pk"] and (post["text"] or post["code"]):
            out.append(post)
    return out


# -- Post normalization ---------------------------------------------------

def _normalize_post(node: Dict[str, Any]) -> Dict[str, Any]:
    """Flatten a Threads ``media`` record into a provider-neutral post dict."""
    user = node.get("user") or {}
    caption = node.get("caption") or {}
    info = node.get("text_post_app_info") or {}
    username = user.get("username") or "unknown"
    code = node.get("code") or ""
    url = "https://www.threads.com/@%s/post/%s" % (username, code) if code else ""
    taken_at = node.get("taken_at")
    created = None
    if isinstance(taken_at, (int, float)) and taken_at > 0:
        created = datetime.fromtimestamp(taken_at, tz=timezone.utc)
    return {
        "pk": str(node.get("pk") or node.get("id") or ""),
        "code": code,
        "url": url,
        "author": {
            "name": user.get("full_name") or username,
            "username": username,
            "avatar_url": user.get("profile_pic_url"),
            "verified": bool(user.get("is_verified")),
        },
        "text": (caption.get("text") or "").strip(),
        "created_at": created,
        "taken_at": taken_at if isinstance(taken_at, (int, float)) else 0,
        "likes": int(node.get("like_count") or 0),
        "reposts": int(info.get("repost_count") or 0),
        "replies": int(info.get("direct_reply_count") or 0),
        "views": 0,
        "images": _image_urls(node),
        "videos": _video_items(node),
        "quote": _normalize_post(share["quoted_post"])
        if isinstance((share := info.get("share_info") or {}).get("quoted_post"), dict)
        else None,
    }


def _best_candidate(candidates: List[Dict[str, Any]]) -> Optional[str]:
    best = None
    best_area = -1
    for cand in candidates or []:
        url = cand.get("url")
        if not url:
            continue
        area = (cand.get("width") or 0) * (cand.get("height") or 0)
        if area > best_area:
            best, best_area = url, area
    return best


def _image_urls(node: Dict[str, Any]) -> List[str]:
    urls: List[str] = []
    iv = node.get("image_versions2") or {}
    best = _best_candidate(iv.get("candidates") or [])
    if best:
        urls.append(best)
    for item in node.get("carousel_media") or []:
        if not isinstance(item, dict):
            continue
        item_iv = item.get("image_versions2") or {}
        best = _best_candidate(item_iv.get("candidates") or [])
        if best and best not in urls:
            urls.append(best)
    return urls


def _video_items(node: Dict[str, Any]) -> List[Dict[str, Any]]:
    videos: List[Dict[str, Any]] = []
    iv = node.get("image_versions2") or {}
    thumb = _best_candidate(iv.get("candidates") or [])
    for version in node.get("video_versions") or []:
        url = version.get("url")
        if url:
            videos.append({"url": url, "thumbnail": thumb})
            break  # versions are the same video at different qualities
    for item in node.get("carousel_media") or []:
        if not isinstance(item, dict):
            continue
        item_iv = item.get("image_versions2") or {}
        item_thumb = _best_candidate(item_iv.get("candidates") or [])
        for version in item.get("video_versions") or []:
            url = version.get("url")
            if url:
                videos.append({"url": url, "thumbnail": item_thumb})
                break
    return videos


# -- JSON-LD fallback -------------------------------------------------------

def _post_from_ldjson(html: str, canonical_url: str) -> Optional[Dict[str, Any]]:
    """Build a post dict from <script type="application/ld+json"> blocks."""
    for block in _LDJSON_RE.findall(html):
        try:
            data = json.loads(html_module.unescape(block.strip()))
        except (json.JSONDecodeError, ValueError):
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("@type") not in ("SocialMediaPosting", "Article", "BlogPosting"):
                continue
            headline = item.get("headline") or ""
            if not headline.strip():
                continue
            author = item.get("author") or {}
            author_name = author.get("name") if isinstance(author, dict) else None
            url = item.get("url") or canonical_url
            username = _username_from_post_url(url)
            image = item.get("image")
            images = []
            if isinstance(image, str) and image.startswith("http"):
                images = [image]
            elif isinstance(image, list):
                images = [i for i in image if isinstance(i, str) and i.startswith("http")]
            return {
                "pk": _shortcode_from_post_url(url) or "",
                "code": _shortcode_from_post_url(url) or "",
                "url": url,
                "author": {
                    "name": author_name or (username or "unknown"),
                    "username": username or "unknown",
                    "avatar_url": None,
                    "verified": False,
                },
                "text": headline.strip(),
                "created_at": _parse_ldjson_date(item.get("datePublished")),
                "taken_at": 0,
                "likes": 0,
                "reposts": 0,
                "replies": 0,
                "views": 0,
                "images": images,
                "videos": [],
                "quote": None,
            }
    return None


def _username_from_post_url(url: str) -> Optional[str]:
    m = re.search(r"threads\.(?:com|net)/@([^/]+)/post/", url or "")
    return m.group(1) if m else None


def _shortcode_from_post_url(url: str) -> Optional[str]:
    m = re.search(r"threads\.(?:com|net)/@[^/]+/post/([A-Za-z0-9_-]+)", url or "")
    return m.group(1) if m else None


def _parse_ldjson_date(value: Any) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


# -- Model mapping --------------------------------------------------------

def _tweet_from_post(post: Dict[str, Any]) -> Tweet:
    author_data = post.get("author") or {}
    author = Author(
        name=author_data.get("name") or author_data.get("username") or "unknown",
        screen_name=author_data.get("username") or "unknown",
        avatar_url=author_data.get("avatar_url"),
        verified=bool(author_data.get("verified")),
        platform="threads",
    )
    media: List[MediaItem] = []
    for image_url in post.get("images") or []:
        media.append(MediaItem(kind="photo", url=image_url, thumbnail_url=image_url))
    for video in post.get("videos") or []:
        media.append(
            MediaItem(
                kind="video",
                url=video.get("url") or "",
                thumbnail_url=video.get("thumbnail"),
            )
        )
    quote_data = post.get("quote")
    return Tweet(
        id=str(post.get("pk") or post.get("code") or ""),
        url=post.get("url") or "",
        author=author,
        created_at=post.get("created_at"),
        text=_linkify_threads_text(post.get("text") or ""),
        media=media,
        likes=int(post.get("likes") or 0),
        reposts=int(post.get("reposts") or 0),
        replies=int(post.get("replies") or 0),
        views=int(post.get("views") or 0),
        lang=None,
        quote=_tweet_from_post(quote_data) if quote_data else None,
    )


def _linkify_threads_text(text: str) -> str:
    """Linkify @mentions and bare URLs in Threads post text."""

    def _link_match(m: "re.Match") -> str:
        url = m.group(0).rstrip(".,;:!?")
        trail = m.group(0)[len(url):]
        return "[%s](%s)%s" % (url, url, trail)

    text = _URL_RE.sub(_link_match, text)

    def _mention_match(m: "re.Match") -> str:
        handle = m.group(1)
        return "[@%s](https://www.threads.com/@%s)" % (handle, handle)

    return _MENTION_RE.sub(_mention_match, text).strip()
