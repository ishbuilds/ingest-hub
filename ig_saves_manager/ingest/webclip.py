"""Web clipping: extract full article content from any URL.

Uses curl-cffi (browser TLS fingerprint) to fetch the page, trafilatura
to extract the main article content + metadata, and html2text to convert
the cleaned HTML to Markdown.  The result is stored in ``web_clips`` and
chunked + embedded into the shared ``post_chunks`` table for RAG.

Entry points:
    parse_web_url(text)   — detect a generic web URL (non-X/Threads/IG)
    ingest_web_url(url)   — fetch, extract, store, embed
"""
from __future__ import annotations

import hashlib
import re
import time
from typing import Callable
from urllib.parse import urlparse

import html2text
import trafilatura
from curl_cffi import requests as cffi_requests
from psycopg.types.json import Jsonb

from ig_saves_manager.db import get_conn
from ig_saves_manager.ingest.jobs import insert_pending, mark
from ig_saves_manager.ingest.models import IngestResult
from ig_saves_manager.ingest.social import _X_URL_RE, _THREADS_URL_RE
from ig_saves_manager.rag import index_web_clip, is_configured as rag_configured

ProgressHook = Callable[[str, str], None]

# Match any http(s) URL in free text.
_GENERIC_URL_RE = re.compile(
    r"https?://[^\s<>\"]+[^\s<>\".,;:!?)]",
    re.IGNORECASE,
)

# Domains that should NEVER be clipped (require auth, dedicated handling).
# X / Threads / Twitter are NOT here — their tweet/thread URLs are filtered
# by _X_URL_RE / _THREADS_URL_RE pattern checks instead. Other X pages that
# fall through (like /i/article/...) are login-walled; they are rejected with
# a clear message rather than stored as JS-shell garbage.
_SKIP_DOMAINS = {
    "instagram.com", "www.instagram.com",
}

# X article URLs (x.com/i/article/<id>). X login-gates articles: the anonymous
# web client never even calls the article API, and the guest-token GraphQL
# route is dead, so these can never be clipped. The carrying post URL
# (x.com/<user>/status/<id>) works — FxTwitter exposes the full article body
# on it — which is what the error message steers the user towards.
_X_ARTICLE_RE = re.compile(
    r"https?://(?:www\.|m\.|mobile\.)?(?:x\.com|twitter\.com)/i/article/\d+",
    re.IGNORECASE,
)
_X_ARTICLE_ERROR = (
    "X Articles can't be read without logging in, and this bot never logs in. "
    "Send the post that links to the article instead "
    "(x.com/<user>/status/<id>) and I'll save the full article from it."
)

# X serves an anonymous JS shell ("We're unable to show this content…") for
# every non-status page. If such a page slips past pattern checks, detect the
# shell text and fail instead of storing it.
_X_SHELL_DOMAINS = {
    "x.com", "www.x.com", "m.x.com", "mobile.x.com",
    "twitter.com", "www.twitter.com",
}
_X_SHELL_MARKERS = (
    "we're unable to show this content",
    "we’re unable to show this content",
    "this page doesn't exist",
    "this page doesn’t exist",
    "javascript is not available",
    "javascript is disabled",
)


def _is_x_article(url: str) -> bool:
    """True for X article URLs (x.com/i/article/...)."""
    return bool(_X_ARTICLE_RE.match(url))


def _looks_like_x_shell(text: str) -> bool:
    """True when the extracted text is X's anonymous login-wall shell."""
    low = (text or "").lower()
    return any(marker in low for marker in _X_SHELL_MARKERS)

# Shared html2text converter (reusable, no per-call state).
_H2T = html2text.HTML2Text()
_H2T.body_width = 0          # no line wrapping
_H2T.ignore_images = False
_H2T.ignore_links = False
_H2T.protect_links = True
_H2T.unicode_snob = True


def _domain_of(url: str) -> str:
    try:
        return urlparse(url).hostname or ""
    except Exception:
        return ""


def parse_web_url(text: str) -> str | None:
    """Extract the first generic web URL from free text.

    Returns None for X / Threads / Instagram URLs (those have dedicated
    ingest paths) or when no URL is found.
    """
    if not text:
        return None
    for m in _GENERIC_URL_RE.finditer(text):
        url = m.group(0).rstrip(".,;:!?)")
        domain = _domain_of(url)
        if domain in _SKIP_DOMAINS:
            continue
        if _X_URL_RE.search(url) or _THREADS_URL_RE.search(url):
            continue
        return url
    return None


def _post_id_for(url: str) -> str:
    """Stable ID for a web clip: first 16 hex chars of SHA-256(url)."""
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def _make_emitter(url: str, source: str, on_progress: ProgressHook | None):
    def emit(stage: str, detail: str = "") -> None:
        suffix = f" detail={detail}" if detail else ""
        print(f"[ingest-web] {stage} source={source} url={url}{suffix}", flush=True)
        if on_progress is None:
            return
        try:
            on_progress(stage, detail)
        except Exception as exc:  # noqa: BLE001
            print(f"[ingest-web] progress hook failed at {stage}: {exc}", flush=True)

    return emit


def _extract_images(html: str) -> list[dict]:
    """Extract image URLs + alt text from the cleaned HTML."""
    images: list[dict] = []
    for m in re.finditer(r'<img[^>]+>', html, re.IGNORECASE):
        tag = m.group(0)
        src = re.search(r'src=["\']([^"\']+)["\']', tag, re.IGNORECASE)
        alt = re.search(r'alt=["\']([^"\']*)["\']', tag, re.IGNORECASE)
        if src:
            images.append({
                "url": src.group(1),
                "alt": alt.group(1) if alt else "",
            })
    return images


def _build_excerpt(markdown: str, max_chars: int = 200) -> str:
    """First paragraph(s) of the markdown, truncated."""
    text = markdown.strip()
    if not text:
        return ""
    # Skip markdown headers (#) to get the first real paragraph.
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and not stripped.startswith("---"):
            return stripped[:max_chars]
    return text[:max_chars]


def _build_markdown_doc(url: str, title: str, author: str, site_name: str,
                        date: str, body_md: str) -> str:
    """Wrap the extracted body with a metadata header."""
    header = f"# {title or 'Untitled'}\n\n"
    meta_parts: list[str] = []
    if author:
        meta_parts.append(f"**Author:** {author}")
    if site_name:
        meta_parts.append(f"**Site:** {site_name}")
    if date:
        meta_parts.append(f"**Date:** {date}")
    meta_parts.append(f"**Source:** {url}")
    if meta_parts:
        header += " | ".join(meta_parts) + "\n\n---\n\n"
    return header + body_md


def ingest_web_url(
    url: str,
    *,
    source: str = "telegram",
    telegram_chat_id=None,
    telegram_message_id=None,
    dry_run: bool = False,
    on_progress: ProgressHook | None = None,
) -> IngestResult:
    """Fetch a web page, extract its content, and store it as a web clip."""
    emit = _make_emitter(url, source, on_progress)
    emit("received", "dry run" if dry_run else "")

    domain = _domain_of(url)
    if not domain:
        emit("failed", "could not parse domain")
        return IngestResult(ok=False, dry_run=dry_run, error="Could not parse that URL")

    post_id = _post_id_for(url)
    conn = get_conn()
    job_id: str | None = None
    try:
        if not dry_run:
            job_id = insert_pending(
                conn,
                url=url,
                normalized_url=url,
                collection_id=None,
                source=source,
                telegram_chat_id=telegram_chat_id,
                telegram_message_id=telegram_message_id,
            )
            conn.commit()
            emit("job_created", str(job_id))

        # X Articles are login-gated — X serves no anonymous SSR and blocks
        # the guest GraphQL route — so fail fast with guidance instead of
        # storing the "unable to show this content" shell.
        if _is_x_article(url):
            if not dry_run and job_id:
                mark(conn, job_id, status="failed", error=_X_ARTICLE_ERROR)
                conn.commit()
            emit("failed", "x article is login-gated")
            return IngestResult(ok=False, dry_run=dry_run, job_id=job_id, error=_X_ARTICLE_ERROR)

        # ── Fetch ────────────────────────────────────────────────────
        # curl-cffi's Chrome TLS fingerprint gets past basic bot checks.
        emit("fetching", domain)
        html = ""
        try:
            resp = cffi_requests.get(url, impersonate="chrome", timeout=20)
            html = resp.text
        except Exception as exc:
            err = f"Fetch failed: {exc}"
            if not dry_run and job_id:
                mark(conn, job_id, status="failed", error=err)
                conn.commit()
            emit("failed", err)
            return IngestResult(ok=False, dry_run=dry_run, job_id=job_id, error=err)

        if not html or len(html.strip()) < 200:
            err = "Page is empty or too short to extract"
            if not dry_run and job_id:
                mark(conn, job_id, status="failed", error=err)
                conn.commit()
            emit("failed", err)
            return IngestResult(ok=False, dry_run=dry_run, job_id=job_id, error=err)

        # ── Extract with trafilatura ────────────────────────────────
        # 1. Cleaned HTML for html2text conversion.
        cleaned_html = trafilatura.extract(
            html, output_format="html", include_images=True, include_tables=True,
        ) or ""
        # 2. Metadata (title, author, date, sitename).
        metadata_text = trafilatura.extract(
            html, with_metadata=True, output_format="txt",
        ) or ""

        if not cleaned_html or len(cleaned_html.strip()) < 100:
            err = "Could not extract article content (page may be JS-rendered or paywalled)"
            if not dry_run and job_id:
                mark(conn, job_id, status="failed", error=err)
                conn.commit()
            emit("failed", err)
            return IngestResult(ok=False, dry_run=dry_run, job_id=job_id, error=err)

        # ── Convert HTML → Markdown via html2text ───────────────────
        body_md = _H2T.handle(cleaned_html).strip()

        if not body_md or len(body_md) < 100:
            err = "Markdown conversion produced no content"
            if not dry_run and job_id:
                mark(conn, job_id, status="failed", error=err)
                conn.commit()
            emit("failed", err)
            return IngestResult(ok=False, dry_run=dry_run, job_id=job_id, error=err)

        # X's anonymous shell is >100 chars of "Log in / Sign up / we're
        # unable to show this content" — it passes the length checks above,
        # so reject it explicitly on X/Twitter domains.
        if domain.lower() in _X_SHELL_DOMAINS and _looks_like_x_shell(body_md):
            err = (
                "That X page needs a logged-in session to read. "
                "Send a direct post link (x.com/<user>/status/<id>) instead."
            )
            if not dry_run and job_id:
                mark(conn, job_id, status="failed", error=err)
                conn.commit()
            emit("failed", "x anonymous shell detected")
            return IngestResult(ok=False, dry_run=dry_run, job_id=job_id, error=err)

        # ── Parse metadata ──────────────────────────────────────────
        title = ""
        author = ""
        date = ""
        site_name = ""
        for line in metadata_text.splitlines():
            low = line.lower()
            if low.startswith("title:"):
                title = line.split(":", 1)[1].strip()
            elif low.startswith("author:"):
                author = line.split(":", 1)[1].strip()
            elif low.startswith("date:"):
                date = line.split(":", 1)[1].strip()
            elif low.startswith("sitename:"):
                site_name = line.split(":", 1)[1].strip()

        # Fallbacks.
        if not title:
            title_match = re.search(
                r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL,
            )
            title = title_match.group(1).strip() if title_match else "Untitled"
        if not site_name:
            site_name = domain.replace("www.", "").capitalize()

        # Extract images from the cleaned HTML.
        images = _extract_images(cleaned_html)
        excerpt = _build_excerpt(body_md)
        markdown_doc = _build_markdown_doc(url, title, author, site_name, date, body_md)
        language = trafilatura.extract(html, output_format="txt", with_metadata=False) and ""
        # Detect language from the extracted text.
        try:
            detected = trafilatura.utils.detect_language(body_md[:1000])
        except Exception:
            detected = None

        emit("fetched", f"{len(body_md)} chars, {len(images)} images")

        # ── Store in web_clips ──────────────────────────────────────
        emit("saving", "")
        raw_json = {
            "url": url,
            "title": title,
            "author": author,
            "site_name": site_name,
            "domain": domain,
            "extracted_chars": len(body_md),
            "image_count": len(images),
        }

        inserted = False
        if dry_run:
            emit("saved", "simulated")
        else:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO web_clips (
                        id, url, canonical_url, title, author, site_name, domain,
                        published_date, excerpt, content_markdown, content_html,
                        images, favicon_url, source_type, language, raw_html
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, NULL, 'article', %s, NULL
                    )
                    ON CONFLICT (id) DO UPDATE SET
                        url               = EXCLUDED.url,
                        canonical_url     = EXCLUDED.canonical_url,
                        title             = EXCLUDED.title,
                        author            = EXCLUDED.author,
                        site_name         = EXCLUDED.site_name,
                        domain            = EXCLUDED.domain,
                        published_date    = EXCLUDED.published_date,
                        excerpt           = EXCLUDED.excerpt,
                        content_markdown  = EXCLUDED.content_markdown,
                        content_html      = EXCLUDED.content_html,
                        images            = EXCLUDED.images,
                        language          = EXCLUDED.language,
                        embedded_at       = NULL
                    RETURNING (xmax = 0) AS inserted
                    """,
                    (
                        post_id,
                        url,
                        url,            # canonical_url (could be refined)
                        title,
                        author or None,
                        site_name or None,
                        domain,
                        date or None,
                        excerpt,
                        body_md,
                        cleaned_html,
                        Jsonb(images),
                        detected,
                    ),
                )
                row = cur.fetchone()
                inserted = bool(row[0]) if row else False
            conn.commit()
            emit("saved", "1 clip")

            # ── Embed for RAG ────────────────────────────────────────
            if rag_configured():
                emit("embedding", "")
                try:
                    index_web_clip(conn, post_id)
                    conn.commit()
                    emit("embedded", "1/1")
                except Exception as exc:  # noqa: BLE001
                    print(f"[ingest-web] embed failed web:{post_id}: {exc}", flush=True)
            else:
                emit("embedding_skipped", "embeddings not configured")

            # Update job.
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE ingest_jobs SET result_platform='web', result_web_clip_id=%s WHERE id=%s",
                    (post_id, job_id),
                )
            mark(conn, job_id, status="done")
            conn.commit()

        emit("done", f"clip_id={post_id}")

        return IngestResult(
            ok=True,
            job_id=job_id,
            pk=None,
            code=post_id,
            media_type=None,
            author_username=domain,
            collection_name="Web Clips",
            already_existed=not inserted if not dry_run else False,
            platform="web",
            post_count=1,
            post_url=url,
        )

    except Exception as e:  # noqa: BLE001
        if not dry_run and job_id:
            try:
                conn.rollback()
                mark(conn, job_id, status="failed", error=str(e) or "Unexpected error")
                conn.commit()
            except Exception:  # noqa: BLE001
                pass
        emit("failed", str(e) or "Unexpected error")
        return IngestResult(
            ok=False, dry_run=dry_run, job_id=job_id, error=str(e) or "Unexpected error"
        )
    finally:
        conn.close()
