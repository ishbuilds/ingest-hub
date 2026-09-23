"""CLI: ``python -m xthread2md <url>`` or ``python -m xthread2md serve``."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path


def _looks_like_url(token: str) -> bool:
    t = token.strip().lower()
    return t.startswith(
        ("http://", "https://", "x.com/", "twitter.com/", "threads.com/", "threads.net/")
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="xthread2md",
        description="Convert X (Twitter) and Threads posts/threads into clean Markdown.",
    )
    sub = parser.add_subparsers(dest="command")

    conv = sub.add_parser("convert", help="Convert a post URL to Markdown.")
    conv.add_argument("url", help="x.com / twitter.com / threads.com post URL")
    conv.add_argument("-o", "--output", help="Write Markdown to this file.")
    conv.add_argument(
        "--download-media",
        action="store_true",
        help="Download photos/thumbnails next to the output file.",
    )
    conv.add_argument("--provider", default="fxtwitter", help="Thread provider to use.")
    conv.add_argument(
        "--pdf",
        metavar="PATH",
        help="Also write a PDF to PATH (needs the 'pdf' extra: pip install xthread2md[pdf]).",
    )
    conv.add_argument(
        "--notion-parent",
        metavar="PAGE_ID",
        help="Also export to Notion under this parent page id.",
    )
    conv.add_argument(
        "--notion-token",
        default=None,
        help="Notion integration token (or set NOTION_TOKEN).",
    )

    serve = sub.add_parser("serve", help="Run the web API server.")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    return parser


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Sugar: `xthread2md <url>` behaves like `xthread2md convert <url>`.
    if argv and argv[0] not in ("convert", "serve", "-h", "--help"):
        if _looks_like_url(argv[0]):
            argv = ["convert"] + argv
    args = build_parser().parse_args(argv)

    if args.command == "serve":
        return _serve(args)
    if args.command == "convert":
        return _convert(args)
    build_parser().print_help()
    return 2


def _convert(args) -> int:
    import os

    from . import download_media, fetch_thread, thread_to_markdown

    try:
        thread = fetch_thread(args.url, provider=args.provider)
    except Exception as exc:  # InvalidUrlError, FetchError, ...
        print("Error: %s" % exc, file=sys.stderr)
        return 1

    media_map = None
    if args.download_media:
        out_path = Path(args.output) if args.output else Path("post.md")
        assets_dir = out_path.parent / (out_path.stem + "_assets")
        print("Downloading media to %s/ ..." % assets_dir)
        media_map = download_media(thread, assets_dir)

    markdown = thread_to_markdown(thread, media_url_map=media_map)

    if args.output:
        out_path = Path(args.output)
        out_path.write_text(markdown, encoding="utf-8")
        print(
            "Wrote %s (%d post%s, %d media item%s)"
            % (
                out_path,
                len(thread.tweets),
                "" if len(thread.tweets) == 1 else "s",
                sum(len(t.media) for t in thread.tweets),
                "",
            )
        )
    else:
        print(markdown, end="")

    if args.pdf:
        try:
            from . import thread_to_pdf
        except ImportError:
            print(
                "PDF export needs the 'pdf' extra: pip install xthread2md[pdf]",
                file=sys.stderr,
            )
            return 1
        try:
            thread_to_pdf(thread, args.pdf)
        except RuntimeError as exc:
            print("Error: %s" % exc, file=sys.stderr)
            return 1
        print("Wrote %s" % args.pdf)

    if args.notion_parent:
        from . import export_to_notion
        from .errors import NotionError

        token = args.notion_token or os.environ.get("NOTION_TOKEN")
        if not token:
            print(
                "Error: Notion export needs --notion-token or the NOTION_TOKEN env var.",
                file=sys.stderr,
            )
            return 1
        try:
            result = export_to_notion(thread, token, args.notion_parent)
        except NotionError as exc:
            print("Error: %s" % exc, file=sys.stderr)
            return 1
        print("Notion page: %s" % result["url"])
    return 0


def _serve(args) -> int:
    try:
        import uvicorn

        from .server import create_app
    except ImportError:
        print(
            "The server needs the 'server' extra: pip install xthread2md[server]",
            file=sys.stderr,
        )
        return 1
    app = create_app()
    print("Serving xthread2md on http://%s:%d" % (args.host, args.port))
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
