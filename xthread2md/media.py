"""Download post media next to the generated Markdown document."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .models import Thread

_USER_AGENT = "xthread2md/0.1"
_TIMEOUT = 60

_KNOWN_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".mp4", ".mov"}


def download_media(thread: Thread, assets_dir: "str | Path") -> Dict[str, str]:
    """Download photos and thumbnails for a thread into ``assets_dir``.

    Video files themselves are left as remote links (they can be very
    large); their thumbnails are downloaded so the document still shows
    a preview offline.

    Returns:
        Mapping of remote URL -> path relative to the assets dir's parent
        (i.e. relative to where the Markdown file lives), ready to pass as
        ``media_url_map`` to :func:`thread_to_markdown`.
    """
    assets = Path(assets_dir)
    assets.mkdir(parents=True, exist_ok=True)

    mapping: Dict[str, str] = {}
    counter = 0
    for tweet in thread.tweets:
        for media in tweet.media + (
            tweet.quote.media if tweet.quote else []
        ):
            remotes = []
            if media.kind == "photo":
                remotes.append((media.url, ".jpg"))
            else:
                if media.thumbnail_url:
                    remotes.append((media.thumbnail_url, ".jpg"))
                # video file itself stays remote
            for remote_url, default_ext in remotes:
                if not remote_url or remote_url in mapping:
                    continue
                ext = _guess_ext(remote_url, default_ext)
                counter += 1
                filename = "%s_%d%s" % (tweet.id, counter, ext)
                dest = assets / filename
                _download(remote_url, dest)
                mapping[remote_url] = os.path.join(assets.name, filename)
    return mapping


def _guess_ext(url: str, default: str) -> str:
    ext = os.path.splitext(urlsplit(url).path)[1].lower()
    return ext if ext in _KNOWN_EXTS else default


def _download(url: str, dest: Path) -> None:
    req = Request(url, headers={"User-Agent": _USER_AGENT})
    with urlopen(req, timeout=_TIMEOUT) as resp, open(dest, "wb") as fh:
        while True:
            chunk = resp.read(1024 * 64)
            if not chunk:
                break
            fh.write(chunk)
