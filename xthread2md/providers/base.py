"""Thread providers: turn a parsed URL into a Thread."""
from __future__ import annotations

from abc import ABC, abstractmethod

from ..models import Thread
from ..urls import ParsedUrl


class ThreadProvider(ABC):
    """Interface for anything that can fetch a post/thread from X."""

    name = "base"

    @abstractmethod
    def fetch_thread(self, parsed: ParsedUrl, on_progress=None) -> Thread:
        """Fetch the post and return its thread, ordered root-first.

        ``on_progress``, when given, is called with the number of posts
        fetched so far after each one arrives.
        """
