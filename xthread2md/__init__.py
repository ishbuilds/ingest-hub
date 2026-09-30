"""xthread2md: convert X (Twitter) posts and threads into clean Markdown."""

from .errors import (
    FetchError,
    InvalidUrlError,
    NotionError,
    TweetNotFoundError,
    XThread2MdError,
)
from .markdown import thread_title, thread_to_markdown
from .media import download_media
from .models import Author, MediaItem, Thread, Tweet
from .providers import PROVIDERS
from .urls import ParsedUrl, parse_status_url

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "PROVIDERS",
    "Author",
    "FetchError",
    "InvalidUrlError",
    "MediaItem",
    "NotionError",
    "ParsedUrl",
    "Thread",
    "Tweet",
    "TweetNotFoundError",
    "XThread2MdError",
    "convert_url",
    "convert_url_to_file",
    "convert_url_to_notion",
    "convert_url_to_pdf",
    "download_media",
    "export_to_notion",
    "fetch_thread",
    "markdown_to_pdf",
    "parse_status_url",
    "render_article_markdown",
    "thread_title",
    "thread_to_blocks",
    "thread_to_markdown",
    "thread_to_pdf",
]


def convert_url_to_pdf(
    url: str, output_path: str, provider: str = "fxtwitter"
) -> str:
    """Fetch a post URL and write it as a PDF file. Returns the output path."""
    from .pdf import convert_url_to_pdf as _convert

    return str(_convert(url, output_path, provider=provider))


def convert_url_to_notion(
    url: str,
    token: str,
    parent_page_id: str,
    provider: str = "fxtwitter",
    title: str = None,
) -> dict:
    """Fetch a post URL and export it to Notion. Returns ``{"page_id", "url"}``."""
    from .notion import convert_url_to_notion as _convert

    return _convert(url, token, parent_page_id, provider=provider, title=title)


def export_to_notion(thread: Thread, token: str, parent_page_id: str, title: str = None) -> dict:
    """Export a Thread to Notion. Returns ``{"page_id", "url"}``."""
    from .notion import export_to_notion as _export

    return _export(thread, token, parent_page_id, title=title)


def thread_to_blocks(thread: Thread) -> list:
    """Convert a Thread into Notion block objects."""
    from .notion import thread_to_blocks as _blocks

    return _blocks(thread)


def thread_to_pdf(thread: Thread, output_path: str) -> str:
    """Render a Thread to a PDF file. Returns the output path."""
    from .pdf import thread_to_pdf as _pdf

    return str(_pdf(thread, output_path))


def markdown_to_pdf(markdown_text: str, output_path: str, title: str = None) -> str:
    """Write a Markdown string to a PDF file. Returns the output path."""
    from .pdf import markdown_to_pdf as _pdf

    return str(_pdf(markdown_text, output_path, title=title))


def fetch_thread(url: str, provider: str = "fxtwitter", on_progress=None) -> Thread:
    """Fetch a post (and its thread ancestors) from a URL.

    If the linked post carries an X Article, the article body is returned
    instead, as a single-post thread whose Markdown text is the full
    article (title, cover, headings, lists, inline images).

    Args:
        url: an x.com / twitter.com post URL, or a threads.com /
            threads.net post or share URL (auto-detected; Threads links
            always use the ``"threads"`` provider).
        provider: key in :data:`PROVIDERS` (default ``"fxtwitter"``).
        on_progress: optional callback receiving the number of posts fetched
            so far, called after each post arrives.

    Raises:
        InvalidUrlError: the URL is not a recognizable post URL (this
            includes ``x.com/i/article/<id>`` links, which cannot be
            resolved to their post without a login — use the
            ``x.com/<user>/status/<id>`` link instead).
        TweetNotFoundError: the post is deleted, private, or the id is wrong.
        FetchError: the provider could not be reached.
    """
    from .threads_urls import is_threads_url, parse_threads_url

    if provider == "threads" or is_threads_url(url):
        return PROVIDERS["threads"].fetch_thread(
            parse_threads_url(url), on_progress=on_progress
        )
    try:
        provider_obj = PROVIDERS[provider]
    except KeyError:
        raise ValueError(
            "Unknown provider %r (available: %s)"
            % (provider, ", ".join(sorted(PROVIDERS)))
        )
    return provider_obj.fetch_thread(parse_status_url(url), on_progress=on_progress)


def convert_url(
    url: str, provider: str = "fxtwitter", media_url_map: dict = None
) -> str:
    """Fetch a post URL and return it as a Markdown document."""
    thread = fetch_thread(url, provider=provider)
    return thread_to_markdown(thread, media_url_map=media_url_map)


def convert_url_to_file(
    url: str,
    output_path: str,
    provider: str = "fxtwitter",
    download_media_files: bool = False,
) -> str:
    """Convert a post URL and write the Markdown document to ``output_path``.

    Returns the Markdown string. When ``download_media_files`` is true,
    photos/thumbnails are saved to ``<output_stem>_assets/`` next to the file
    and referenced with relative paths.
    """
    from pathlib import Path

    out = Path(output_path)
    thread = fetch_thread(url, provider=provider)
    media_map = None
    if download_media_files:
        assets_dir = out.parent / (out.stem + "_assets")
        media_map = download_media(thread, assets_dir)
    markdown = thread_to_markdown(thread, media_url_map=media_map)
    out.write_text(markdown, encoding="utf-8")
    return markdown


def render_article_markdown(article: dict) -> str:
    """Render an X Article's Draft.js content blocks to Markdown.

    ``article`` is the ``tweet["article"]`` payload from the FxEmbed API.
    """
    from .articles import render_article_markdown as _render

    return _render(article)
