"""Parsing of Threads (threads.com / threads.net) post URLs."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse

from .errors import InvalidUrlError

# /@user/post/<shortcode>
_POST_RE = re.compile(r"^/@([^/]+)/post/([A-Za-z0-9_-]+)", re.IGNORECASE)
# /t/<shortcode>  (short link, no username; resolves via redirect)
_T_RE = re.compile(r"^/t/([A-Za-z0-9_-]+)/?$", re.IGNORECASE)
# /share/<code>  (share link; resolves via redirect to the canonical post URL)
_SHARE_RE = re.compile(r"^/share/([A-Za-z0-9_-]+)/?$", re.IGNORECASE)

_VALID_HOSTS = frozenset(
    {
        "threads.com",
        "www.threads.com",
        "threads.net",
        "www.threads.net",
    }
)


@dataclass(frozen=True)
class ParsedThreadsUrl:
    """A normalized Threads post URL."""

    username: Optional[str]
    shortcode: str
    canonical_url: str
    needs_resolve: bool = False  # True for /share/ and /t/ links


def is_threads_url(url: str) -> bool:
    """True if the URL looks like a Threads link (any supported form)."""
    try:
        parts = urlparse(url.strip())
        if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url.strip()):
            parts = urlparse("https://" + url.strip())
    except ValueError:
        return False
    host = (parts.netloc or "").lower()
    if host not in _VALID_HOSTS:
        return False
    path = parts.path or ""
    return bool(_POST_RE.match(path) or _T_RE.match(path) or _SHARE_RE.match(path))


def parse_threads_url(url: str) -> ParsedThreadsUrl:
    """Parse a Threads post URL into its username and shortcode.

    Accepts threads.com / threads.net (www variants), with or without scheme
    and with any query string / fragment.

    ``/share/<code>`` and ``/t/<code>`` links carry no username; they are
    marked ``needs_resolve`` and the provider follows the redirect to the
    canonical ``/@user/post/<shortcode>`` URL before parsing the page.

    Raises:
        InvalidUrlError: if the URL is not a recognizable Threads post URL.
    """
    original = url
    url = url.strip()
    if not url:
        raise InvalidUrlError("Empty URL.")
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        url = "https://" + url

    try:
        parts = urlparse(url)
    except ValueError as exc:
        raise InvalidUrlError("Could not parse URL %r: %s" % (original, exc))

    host = (parts.netloc or "").lower()
    if host not in _VALID_HOSTS:
        raise InvalidUrlError(
            "Not a Threads URL: %r (expected threads.com or threads.net)." % original
        )

    path = parts.path or ""
    match = _POST_RE.match(path)
    if match:
        username = match.group(1)
        shortcode = match.group(2)
        canonical = "https://www.threads.com/@%s/post/%s" % (username, shortcode)
        return ParsedThreadsUrl(
            username=username, shortcode=shortcode, canonical_url=canonical
        )

    match = _T_RE.match(path) or _SHARE_RE.match(path)
    if match:
        # No username embedded; the provider resolves the redirect first.
        return ParsedThreadsUrl(
            username=None,
            shortcode=match.group(1),
            canonical_url=url,
            needs_resolve=True,
        )

    raise InvalidUrlError(
        "URL does not look like a Threads post link: %r "
        "(expected .../@user/post/<id>, /t/<id> or /share/<code>)." % original
    )
