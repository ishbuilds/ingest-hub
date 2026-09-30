"""Instagram CDN download helpers."""
from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen


_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

_IMAGE_CT_TO_EXT: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "image/bmp": ".bmp",
}

_ALLOWED_IMG_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif", ".bmp"}

_VIDEO_CT_TO_EXT: dict[str, str] = {
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
}

_ALLOWED_VIDEO_EXTS = {".mp4", ".mov", ".webm"}


class VideoTooLargeError(ValueError):
    """Raised when a video exceeds the configured byte cap."""


def guess_video_ext(url: str, content_type: str | None) -> str:
    if content_type:
        base = content_type.split(";", 1)[0].strip().lower()
        if base in _VIDEO_CT_TO_EXT:
            return _VIDEO_CT_TO_EXT[base]
    suffix = Path(urlparse(url).path).suffix.lower()
    if suffix in _ALLOWED_VIDEO_EXTS:
        return suffix
    return ".mp4"


def download_video_bytes(
    url: str,
    timeout_s: float,
    user_agent: str,
    *,
    max_bytes: int,
    authenticated: bool = False,
) -> tuple[bytes, str]:
    """Download video bytes, streamed in chunks with a hard size cap."""
    headers = {
        "User-Agent": user_agent,
        "Accept": "video/mp4,video/*,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.instagram.com/",
        "Origin": "https://www.instagram.com",
        "Cache-Control": "no-cache",
    }
    if authenticated:
        session_id = os.environ.get("INSTAGRAM_SESSION_ID", "").strip()
        if session_id:
            headers["Cookie"] = f"sessionid={session_id}"
    try:
        with urlopen(Request(url, headers=headers), timeout=timeout_s) as resp:
            ct = resp.headers.get("Content-Type", "video/mp4")
            base_ct = ct.split(";", 1)[0].strip().lower()
            if base_ct and not base_ct.startswith("video/"):
                raise ValueError(f"Unexpected Content-Type: {base_ct!r}")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise VideoTooLargeError(
                        f"Video exceeds {max_bytes} byte cap "
                        f"({total / 1024 / 1024:.1f} MiB read)"
                    )
                chunks.append(chunk)
            data = b"".join(chunks)
            if not data:
                raise ValueError("Empty response body")
            return data, ct
    except HTTPError as exc:
        if exc.code == 403:
            raise PermissionError(f"HTTP 403 — {build_403_hint(url)}") from exc
        raise


def download_video_public_first(
    url: str, timeout_s: float, user_agent: str, *, max_bytes: int
) -> tuple[bytes, str]:
    """Download video without credentials, retrying a 403 with the session cookie."""
    try:
        return download_video_bytes(url, timeout_s, user_agent, max_bytes=max_bytes)
    except PermissionError:
        if not os.environ.get("INSTAGRAM_SESSION_ID", "").strip():
            raise
        print("  Public CDN access denied; trying authenticated fallback...")
        return download_video_bytes(
            url, timeout_s, user_agent, max_bytes=max_bytes, authenticated=True
        )


def guess_ext(url: str, content_type: str | None) -> str:
    if content_type:
        base = content_type.split(";", 1)[0].strip().lower()
        if base in _IMAGE_CT_TO_EXT:
            return _IMAGE_CT_TO_EXT[base]
    suffix = Path(urlparse(url).path).suffix.lower()
    if suffix in _ALLOWED_IMG_EXTS:
        return ".jpg" if suffix == ".jpeg" else suffix
    return ".jpg"


def extract_ig_cdn_expiry(url: str) -> datetime | None:
    query = parse_qs(urlparse(url).query)
    raw = (query.get("oe") or query.get("e") or [None])[0]
    if not raw:
        return None
    candidate = raw.strip()
    for prefix in ("0x", "0X"):
        if candidate.startswith(prefix):
            candidate = candidate[len(prefix):]
    for base in (16, 10):
        try:
            ts = int(candidate, base)
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            continue
    return None


def build_403_hint(url: str) -> str:
    expiry = extract_ig_cdn_expiry(url)
    if expiry:
        now = datetime.now(timezone.utc)
        if expiry <= now:
            return f"CDN signature expired at {expiry.isoformat()} — URL refresh needed."
        return f"CDN signature valid until {expiry.isoformat()} but access denied (permissions/anti-hotlink)."
    return "CDN URL may be stale or post is not accessible."


def download_image_bytes(
    url: str,
    timeout_s: float,
    user_agent: str,
    *,
    authenticated: bool = False,
) -> tuple[bytes, str]:
    """Download image bytes, optionally including the fallback session."""
    headers = {
        "User-Agent": user_agent,
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.instagram.com/",
        "Origin": "https://www.instagram.com",
        "Cache-Control": "no-cache",
    }
    if authenticated:
        session_id = os.environ.get("INSTAGRAM_SESSION_ID", "").strip()
        if session_id:
            headers["Cookie"] = f"sessionid={session_id}"
    try:
        with urlopen(Request(url, headers=headers), timeout=timeout_s) as resp:
            ct = resp.headers.get("Content-Type", "image/jpeg")
            base_ct = ct.split(";", 1)[0].strip().lower()
            if base_ct and not base_ct.startswith("image/"):
                raise ValueError(f"Unexpected Content-Type: {base_ct!r}")
            data = resp.read()
            if not data:
                raise ValueError("Empty response body")
            return data, ct
    except HTTPError as exc:
        if exc.code == 403:
            raise PermissionError(f"HTTP 403 — {build_403_hint(url)}") from exc
        raise


def download_image_public_first(
    url: str, timeout_s: float, user_agent: str
) -> tuple[bytes, str]:
    """Download without credentials, retrying a 403 with the session cookie."""
    try:
        return download_image_bytes(url, timeout_s, user_agent)
    except PermissionError:
        if not os.environ.get("INSTAGRAM_SESSION_ID", "").strip():
            raise
        print("  Public CDN access denied; trying authenticated fallback...")
        return download_image_bytes(
            url,
            timeout_s,
            user_agent,
            authenticated=True,
        )


def download_social_image(
    url: str, timeout_s: float, user_agent: str
) -> tuple[bytes, str]:
    """Download an image from X / Threads CDN.

    Unlike Instagram, these CDNs don't require Referer/Origin headers or
    authenticated fallbacks — a plain GET with a browser UA works.
    """
    headers = {
        "User-Agent": user_agent,
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        with urlopen(Request(url, headers=headers), timeout=timeout_s) as resp:
            ct = resp.headers.get("Content-Type", "image/jpeg")
            base_ct = ct.split(";", 1)[0].strip().lower()
            if base_ct and not base_ct.startswith("image/"):
                raise ValueError(f"Unexpected Content-Type: {base_ct!r}")
            data = resp.read()
            if not data:
                raise ValueError("Empty response body")
            return data, ct
    except HTTPError as exc:
        raise Exception(f"HTTP {exc.code} — {exc.reason}") from exc
