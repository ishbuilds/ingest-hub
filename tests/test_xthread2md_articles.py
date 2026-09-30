"""Tests for X Article extraction in the vendored xthread2md copy.

Covers article detection, Draft.js -> Markdown rendering, the /i/article/
URL rejection, the provider's article early-return, and Markdown
integration (no duplicate inline images). All offline except one live
test, which only runs when XT2MD_LIVE=1.
"""
import os
import unittest
from unittest.mock import patch

from xthread2md.articles import (
    article_created_at,
    article_media_items,
    has_article,
    render_article_markdown,
)
from xthread2md.errors import InvalidUrlError
from xthread2md.models import Author, Thread, Tweet
from xthread2md.providers.fxtwitter import FxTwitterProvider
from xthread2md import thread_to_markdown
from xthread2md.urls import parse_status_url


def _article_fixture():
    return {
        "id": "111",
        "title": "Test Article",
        "preview_text": "preview",
        "created_at": "2026-01-02T03:04:05.000Z",
        "cover_media": {
            "media_info": {"original_img_url": "https://pbs.twimg.com/media/cover.jpg"}
        },
        "media_entities": [
            {
                "media_id": "9001",
                "media_info": {
                    "original_img_url": "https://pbs.twimg.com/media/inline1.jpg"
                },
            },
            {
                "media_id": "9002",
                "media_info": {
                    "original_img_url": "https://pbs.twimg.com/media/inline2.jpg"
                },
            },
        ],
        "content": {
            "blocks": [
                {
                    "key": "a",
                    "type": "unstyled",
                    "text": "Hello bold and italic link.",
                    "inlineStyleRanges": [
                        {"offset": 6, "length": 4, "style": "Bold"},
                        {"offset": 15, "length": 6, "style": "Italic"},
                    ],
                    "entityRanges": [{"offset": 22, "length": 4, "key": 0}],
                    "data": {},
                },
                {"key": "b", "type": "header-one", "text": "Section One",
                 "inlineStyleRanges": [], "entityRanges": [], "data": {}},
                {"key": "c", "type": "header-two", "text": "Sub Section",
                 "inlineStyleRanges": [], "entityRanges": [], "data": {}},
                {"key": "d", "type": "blockquote", "text": "quoted words here",
                 "inlineStyleRanges": [], "entityRanges": [], "data": {}},
                {"key": "e", "type": "ordered-list-item", "text": "first",
                 "inlineStyleRanges": [], "entityRanges": [], "data": {}},
                {"key": "f", "type": "ordered-list-item", "text": "nested",
                 "inlineStyleRanges": [], "entityRanges": [],
                 "data": {"depth": 1}},
                {"key": "g", "type": "unordered-list-item", "text": "bullet",
                 "inlineStyleRanges": [], "entityRanges": [], "data": {}},
                {"key": "h", "type": "atomic", "text": " ",
                 "inlineStyleRanges": [],
                 "entityRanges": [{"offset": 0, "length": 1, "key": 1}],
                 "data": {}},
                {"key": "i", "type": "atomic", "text": " ",
                 "inlineStyleRanges": [],
                 "entityRanges": [{"offset": 0, "length": 1, "key": 2}],
                 "data": {}},
                {"key": "j", "type": "atomic", "text": " ",
                 "inlineStyleRanges": [],
                 "entityRanges": [{"offset": 0, "length": 1, "key": 3}],
                 "data": {}},
                {"key": "k", "type": "unstyled", "text": "I \U0001f499 X",
                 "inlineStyleRanges": [],
                 "entityRanges": [{"offset": 2, "length": 1, "key": 4}],
                 "data": {}},
                {"key": "l", "type": "code-block", "text": "print('hi')",
                 "inlineStyleRanges": [], "entityRanges": [], "data": {}},
                {"key": "m", "type": "fancy", "text": "kept anyway",
                 "inlineStyleRanges": [], "entityRanges": [], "data": {}},
            ],
            "entityMap": [
                {"key": "0", "value": {"type": "LINK", "mutability": "Mutable",
                                      "data": {"url": "https://example.com"}}},
                {"key": "1", "value": {"type": "MEDIA", "mutability": "Immutable",
                                      "data": {"mediaItems": [{"mediaId": "9001"}]}}},
                {"key": "2", "value": {"type": "DIVIDER", "mutability": "Immutable",
                                      "data": {}}},
                {"key": "3", "value": {"type": "TWEET", "mutability": "Immutable",
                                      "data": {"tweetId": "555"}}},
                {"key": "4", "value": {"type": "TWEMOJI", "mutability": "Immutable",
                                      "data": {"url": "https://abs-0.twimg.com/emoji/v2/svg/1f499.svg"}}},
            ],
        },
    }


def _payload_with_article():
    return {
        "id": "2032489770648256956",
        "url": "https://x.com/neural_avb/status/2032489770648256956",
        "text": "teaser text",
        "author": {"screen_name": "neural_avb", "name": "AVB"},
        "created_at": "Fri Mar 13 16:11:37 +0000 2026",
        "article": _article_fixture(),
        "likes": 10,
        "retweets": 2,
        "replies": 1,
        "views": 100,
        "lang": "en",
    }


class ArticleDetectionTest(unittest.TestCase):
    def test_has_article_true(self):
        self.assertTrue(has_article({"article": _article_fixture()}))

    def test_has_article_false_cases(self):
        self.assertFalse(has_article({}))
        self.assertFalse(has_article({"article": None}))
        self.assertFalse(has_article({"article": {"content": {}}}))
        self.assertFalse(has_article({"article": {"content": {"blocks": []}}}))


class ArticleRenderTest(unittest.TestCase):
    def test_render_all_block_types(self):
        md = render_article_markdown(_article_fixture())
        lines = md.splitlines()
        self.assertEqual(lines[0], "Test Article")
        self.assertIn("![Cover](https://pbs.twimg.com/media/cover.jpg)", md)
        self.assertIn("Hello **bold** and *italic* [link](https://example.com).", md)
        self.assertIn("## Section One", md)
        self.assertIn("### Sub Section", md)
        self.assertIn("> quoted words here", md)
        self.assertIn("1. first", md)
        self.assertIn("  1. nested", md)  # depth-1 indentation
        self.assertIn("- bullet", md)
        self.assertIn("![Image](https://pbs.twimg.com/media/inline1.jpg)", md)
        self.assertIn("\n---\n", md)  # divider
        self.assertIn("[Embedded X post](https://x.com/i/status/555)", md)
        self.assertIn("I \U0001f499 X", md)  # emoji text kept as-is
        self.assertIn("```\nprint('hi')\n```", md)
        self.assertIn("kept anyway", md)  # unknown block type degrades gracefully

    def test_render_missing_title_and_cover(self):
        article = _article_fixture()
        del article["title"]
        del article["cover_media"]
        md = render_article_markdown(article)
        self.assertTrue(md.startswith("Hello **bold**"))
        self.assertNotIn("![Cover]", md)

    def test_media_items_cover_first_then_inline_in_order(self):
        items = article_media_items(_article_fixture())
        self.assertEqual(
            [i.url for i in items],
            [
                "https://pbs.twimg.com/media/cover.jpg",
                "https://pbs.twimg.com/media/inline1.jpg",
            ],
        )
        self.assertTrue(all(i.kind == "photo" for i in items))

    def test_created_at_parses_iso(self):
        created = article_created_at(_article_fixture())
        self.assertIsNotNone(created)
        self.assertEqual((created.year, created.month, created.day), (2026, 1, 2))

    def test_created_at_missing(self):
        self.assertIsNone(article_created_at({}))


class ArticleProviderTest(unittest.TestCase):
    def test_fetch_thread_returns_single_article_tweet(self):
        payload = _payload_with_article()
        seen = []
        with patch.object(
            FxTwitterProvider, "_fetch_status", lambda self, s, i: payload
        ):
            thread = FxTwitterProvider().fetch_thread(
                parse_status_url(
                    "https://x.com/neural_avb/status/2032489770648256956"
                ),
                on_progress=seen.append,
            )
        self.assertEqual(seen, [1])
        self.assertEqual(len(thread.tweets), 1)
        tweet = thread.root
        self.assertEqual(tweet.id, "2032489770648256956")
        self.assertEqual(tweet.author.screen_name, "neural_avb")
        self.assertTrue(tweet.text.startswith("Test Article"))
        self.assertIn("## Section One", tweet.text)
        self.assertEqual(len(tweet.media), 2)  # cover + inline image
        self.assertIsNotNone(tweet.created_at)
        self.assertEqual(tweet.created_at.year, 2026)

    def test_fetch_thread_without_article_walks_chain(self):
        """A post without an article keeps the reply-chain behaviour."""
        payloads = {
            "2": {
                "id": "2",
                "text": "child",
                "author": {"screen_name": "u"},
                "replying_to_status": "1",
                "replying_to": {"screen_name": "u"},
            },
            "1": {"id": "1", "text": "root", "author": {"screen_name": "u"}},
        }
        with patch.object(
            FxTwitterProvider, "_fetch_status", lambda self, s, i: payloads[i]
        ):
            thread = FxTwitterProvider().fetch_thread(
                parse_status_url("https://x.com/u/status/2")
            )
        self.assertEqual([t.id for t in thread.tweets], ["1", "2"])


class ArticleUrlTest(unittest.TestCase):
    def test_article_id_url_rejected_with_guidance(self):
        with self.assertRaisesRegex(InvalidUrlError, "status"):
            parse_status_url("https://x.com/i/article/2032436285827338240")

    def test_status_url_still_parses(self):
        parsed = parse_status_url(
            "https://x.com/neural_avb/status/2032489770648256956"
        )
        self.assertEqual(parsed.status_id, "2032489770648256956")


class ArticleMarkdownIntegrationTest(unittest.TestCase):
    def _article_thread(self):
        tweet = Tweet(
            id="2032489770648256956",
            url="https://x.com/neural_avb/status/2032489770648256956",
            author=Author(name="AVB", screen_name="neural_avb"),
            created_at=None,
            text=render_article_markdown(_article_fixture()),
            media=article_media_items(_article_fixture()),
        )
        return Thread(
            tweets=[tweet],
            source_url="https://x.com/neural_avb/status/2032489770648256956",
        )

    def test_markdown_document_has_single_title_and_no_duplicate_images(self):
        md = thread_to_markdown(self._article_thread())
        self.assertEqual(md.splitlines()[0], "# Test Article")
        # Cover appears once (inline) — no trailing gallery duplication.
        self.assertEqual(md.count("https://pbs.twimg.com/media/cover.jpg"), 1)
        self.assertEqual(md.count("https://pbs.twimg.com/media/inline1.jpg"), 1)
        self.assertNotIn("![Photo]", md)


@unittest.skipUnless(
    os.environ.get("XT2MD_LIVE") == "1", "live provider test; set XT2MD_LIVE=1"
)
class ArticleLiveTest(unittest.TestCase):
    def test_live_article_extracts_full_body(self):
        from xthread2md import fetch_thread

        thread = fetch_thread("https://x.com/neural_avb/status/2032489770648256956")
        self.assertEqual(len(thread.tweets), 1)
        text = thread.root.text
        self.assertTrue(text.startswith("OpenClaw RL, explained clearly"))
        self.assertIn("## ", text)  # article headings rendered
        self.assertGreater(len(text), 5000)  # full body, not a preview
        self.assertEqual(thread.root.author.screen_name, "neural_avb")
        md = thread_to_markdown(thread)
        self.assertTrue(md.startswith("# OpenClaw RL, explained clearly"))


if __name__ == "__main__":
    unittest.main()
