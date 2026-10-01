"""Provider-level tests for same-author X self-reply chain enforcement.

Uses fixture payloads that mimic the FxTwitter public API shape so the
provider's ancestor-walk logic is exercised without network calls.
"""
import unittest
from unittest.mock import patch

from xthread2md.providers.fxtwitter import FxTwitterProvider
from xthread2md.urls import ParsedUrl


def _payload(
    *,
    id,
    screen_name="alice",
    url_screen=None,
    replying_to_status=None,
    replying_to_screen=None,
    text="",
):
    """Build a minimal FxTwitter-compatible tweet payload."""
    url_screen = url_screen or screen_name or "someone"
    display_name = screen_name.title() if isinstance(screen_name, str) and screen_name else None
    return {
        "id": str(id),
        "url": f"https://x.com/{url_screen}/status/{id}",
        "author": {
            "name": display_name,
            "screen_name": screen_name,
            "avatar_url": None,
            "verification": {"verified": False},
        },
        "created_at": "Mon Jan 01 12:00:00 2026",
        "text": text or f"Post {id}",
        "raw_text": {"text": text or f"Post {id}", "facets": []},
        "media": {},
        "likes": 0,
        "retweets": 0,
        "replies": 0,
        "views": 0,
        "lang": "en",
        "replying_to_status": replying_to_status,
        "replying_to": {"screen_name": replying_to_screen} if replying_to_screen else None,
    }


def _parsed(screen, status_id):
    return ParsedUrl(
        username=screen,
        status_id=str(status_id),
        canonical_url=f"https://x.com/{screen}/status/{status_id}",
    )


class SameAuthorChainTests(unittest.TestCase):
    """Verify that fetch_thread enforces same-author self-reply membership."""

    def setUp(self):
        self.provider = FxTwitterProvider()

    def _run(self, payloads_by_id, screen, status_id):
        """Mock _fetch_status with a dict of {id: payload} and run fetch_thread."""
        def fake_fetch(_screen, sid):
            sid = str(sid)
            if sid not in payloads_by_id:
                raise Exception(f"unexpected fetch for id={sid}")
            return payloads_by_id[sid]
        with patch.object(self.provider, "_fetch_status", side_effect=fake_fetch):
            return self.provider.fetch_thread(_parsed(screen, status_id))

    # ── 1. Root post with no parent → one post ──────────────────────

    def test_root_no_parent(self):
        """A standalone post with no reply parent yields exactly one post."""
        thread = self._run(
            {"100": _payload(id=100, screen_name="alice")},
            "alice", 100,
        )
        self.assertEqual(len(thread), 1)
        self.assertEqual(thread.tweets[0].id, "100")

    # ── 2. Three same-author self-replies → three posts root-first ──

    def test_three_same_author_replies(self):
        """A chain of 3 same-author self-replies returns 3 posts root-first."""
        thread = self._run(
            {
                "102": _payload(id=102, screen_name="alice", replying_to_status=101, replying_to_screen="alice"),
                "101": _payload(id=101, screen_name="alice", replying_to_status=100, replying_to_screen="alice"),
                "100": _payload(id=100, screen_name="alice"),
            },
            "alice", 102,  # link the last reply
        )
        self.assertEqual(len(thread), 3)
        self.assertEqual([t.id for t in thread.tweets], ["100", "101", "102"])

    # ── 3. Target replies directly to another author → target only ──

    def test_target_replies_to_other_author(self):
        """If the linked post replies to a different author, only the target is kept."""
        thread = self._run(
            {
                "200": _payload(id=200, screen_name="alice", replying_to_status=199, replying_to_screen="bob"),
                "199": _payload(id=199, screen_name="bob"),
            },
            "alice", 200,
        )
        self.assertEqual(len(thread), 1)
        self.assertEqual(thread.tweets[0].id, "200")

    # ── 4. Chain whose earlier parent replies to another author ─────

    def test_contiguous_same_author_suffix(self):
        """Include only the contiguous same-author suffix.

        alice/302 → alice/301 → alice/300 → bob/299
        Linking 302 should yield [300, 301, 302] — bob/299 is excluded.
        """
        thread = self._run(
            {
                "302": _payload(id=302, screen_name="alice", replying_to_status=301, replying_to_screen="alice"),
                "301": _payload(id=301, screen_name="alice", replying_to_status=300, replying_to_screen="alice"),
                "300": _payload(id=300, screen_name="alice", replying_to_status=299, replying_to_screen="bob"),
                "299": _payload(id=299, screen_name="bob"),
            },
            "alice", 302,
        )
        self.assertEqual(len(thread), 3)
        self.assertEqual([t.id for t in thread.tweets], ["300", "301", "302"])

    # ── 5. Handle comparison is case-insensitive ────────────────────

    def test_case_insensitive_author(self):
        """Author handles matching with different case should be treated as same author."""
        thread = self._run(
            {
                "402": _payload(id=402, screen_name="Alice", replying_to_status=401, replying_to_screen="alice"),
                "401": _payload(id=401, screen_name="ALICE", replying_to_status=400, replying_to_screen="Alice"),
                "400": _payload(id=400, screen_name="alice"),
            },
            "Alice", 402,
        )
        self.assertEqual(len(thread), 3)
        self.assertEqual([t.id for t in thread.tweets], ["400", "401", "402"])

    def test_missing_target_handle_with_missing_handle_parent(self):
        """A missing target handle must prevent all ancestor merging."""
        thread = self._run(
            {
                "451": _payload(
                    id=451,
                    screen_name=None,
                    url_screen="alice",
                    replying_to_status=450,
                    replying_to_screen=None,
                ),
                "450": _payload(id=450, screen_name=None, url_screen="alice"),
            },
            "alice", 451,
        )
        self.assertEqual(len(thread), 1)
        self.assertEqual(thread.tweets[0].id, "451")

    def test_missing_target_handle_with_named_parent(self):
        """A missing target handle must prevent merging even with a named parent."""
        thread = self._run(
            {
                "461": _payload(
                    id=461,
                    screen_name="",
                    url_screen="alice",
                    replying_to_status=460,
                    replying_to_screen="alice",
                ),
                "460": _payload(id=460, screen_name="alice"),
            },
            "alice", 461,
        )
        self.assertEqual(len(thread), 1)
        self.assertEqual(thread.tweets[0].id, "461")

    def test_placeholder_parent_author_stops_walk(self):
        """A placeholder parent handle must stop the ancestor walk."""
        thread = self._run(
            {
                "472": _payload(id=472, screen_name="alice", replying_to_status=471, replying_to_screen="alice"),
                "471": _payload(id=471, screen_name="unknown"),
            },
            "alice", 472,
        )
        self.assertEqual(len(thread), 1)
        self.assertEqual(thread.tweets[0].id, "472")

    # ── 6. Cycle protection still terminates ────────────────────────

    def test_cycle_protection(self):
        """A cycle in replying_to_status must terminate, not loop forever."""
        thread = self._run(
            {
                "501": _payload(id=501, screen_name="alice", replying_to_status=500, replying_to_screen="alice"),
                "500": _payload(id=500, screen_name="alice", replying_to_status=501, replying_to_screen="alice"),
            },
            "alice", 501,
        )
        # Should terminate with at most 2 posts (cycle detected by `seen`).
        self.assertLessEqual(len(thread), 2)

    # ── 7. Maximum depth still applies ──────────────────────────────

    def test_max_depth(self):
        """A chain longer than MAX_THREAD_DEPTH is truncated."""
        from xthread2md.providers.fxtwitter import MAX_THREAD_DEPTH
        n = MAX_THREAD_DEPTH + 10
        payloads = {}
        for i in range(n, 0, -1):
            parent = i - 1 if i > 1 else None
            parent_screen = "alice" if parent else None
            payloads[str(i)] = _payload(
                id=i, screen_name="alice",
                replying_to_status=parent,
                replying_to_screen=parent_screen,
            )
        # Link the deepest post (id=n); the walk goes up to id=1.
        thread = self._run(payloads, "alice", n)
        self.assertLessEqual(len(thread), MAX_THREAD_DEPTH)

    # ── 8. Malformed/missing parent author stops safely ─────────────

    def test_missing_parent_author(self):
        """A parent with no screen_name must stop the walk, not merge."""
        bad_parent = _payload(id=601, screen_name=None, url_screen="someone", replying_to_status=None)
        bad_parent["author"]["screen_name"] = None
        thread = self._run(
            {
                "602": _payload(id=602, screen_name="alice", replying_to_status=601, replying_to_screen=""),
                "601": bad_parent,
            },
            "alice", 602,
        )
        self.assertEqual(len(thread), 1)
        self.assertEqual(thread.tweets[0].id, "602")

    def test_replying_to_as_plain_string(self):
        """Some API responses carry replying_to as a plain screen-name string.

        The ancestor walk must handle it like the dict shape instead of
        raising AttributeError ('str' object has no attribute 'get').
        """
        def string_payload(id, screen_name, parent_id, parent_screen):
            p = _payload(
                id=id, screen_name=screen_name,
                replying_to_status=parent_id,
                replying_to_screen=None,
            )
            p["replying_to"] = parent_screen  # plain string, not {"screen_name": ...}
            return p

        thread = self._run(
            {
                "700": string_payload(700, "alice", 699, "alice"),
                "699": string_payload(699, "alice", 698, "alice"),
                "698": _payload(id=698, screen_name="alice"),
            },
            "alice", 700,
        )
        self.assertEqual(len(thread), 3)
        self.assertEqual([t.id for t in thread.tweets], ["698", "699", "700"])


if __name__ == "__main__":
    unittest.main()
