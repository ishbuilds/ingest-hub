"""Parsing of X (Twitter) post URLs."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse

from .errors import InvalidUrlError

# /<user>/status/<id>  or  /<user>/statuses/<id>
_STATUS_RE = re.compile(r"^/([^/]+)/status(?:es)?/(\d+)", re.IGNORECASE)
# /i/status/<id>  (no username in the URL)
_I_STATUS_RE = re.compile(r"^/i/status/(\d+)", re.IGNORECASE)
# /i/article/<id> — not resolvable to a post without a login; see below.
_I_ARTICLE_RE = re.compile(r"^/i/article/(\d+)", re.IGNORECASE)

_VALID_HOSTS = frozenset(
    {
        "x.com",
        "www.x.com",
        "mobile.x.com",
        "twitter.com",
        "www.twitter.com",
        "mobile.twitter.com",
        # FixTweet-compatible mirrors also resolve to the same posts.
        "fxtwitter.com",
        "vxtwitter.com",
        "fixupx.com",
    }
)


@dataclass(frozen=True)
class ParsedUrl:
    """A normalized X post URL."""

    username: Optional[str]
    status_id: str
    canonical_url: str


def parse_status_url(url: str) -> ParsedUrl:
    """Parse an X/Twitter post URL into its username and status id.

    Accepts x.com, twitter.com (and www/mobile variants), with or without
    scheme and with any query string / fragment (e.g. ``?s=46`` share links).

    Raises:
        InvalidUrlError: if the URL is not a recognizable post URL.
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
            "Not an X/Twitter URL: %r (expected x.com or twitter.com)." % original
        )

    path = parts.path or ""
    if _I_ARTICLE_RE.match(path):
        # An X Article id is not a post id, and no public endpoint maps one
        # to its enclosing post — point at the URL form that does work.
        raise InvalidUrlError(
            "That is an X Article link (x.com/i/article/<id>), which cannot "
            "be resolved to its post without a login. Paste the "
            "x.com/<user>/status/<id> link of the post containing the "
            "article instead."
        )
    match = _I_STATUS_RE.match(path)
    if match:
        username = None
        status_id = match.group(1)
    else:
        match = _STATUS_RE.match(path)
        if not match:
            raise InvalidUrlError(
                "URL does not look like a post link: %r "
                "(expected .../<user>/status/<id>)." % original
            )
        username = match.group(1)
        status_id = match.group(2)

    if username:
        canonical_url = "https://x.com/%s/status/%s" % (username, status_id)
    else:
        canonical_url = "https://x.com/i/status/%s" % status_id
    return ParsedUrl(username=username, status_id=status_id, canonical_url=canonical_url)
