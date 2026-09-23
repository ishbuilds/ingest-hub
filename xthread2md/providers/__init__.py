"""Provider registry."""
from .base import ThreadProvider
from .fxtwitter import FxTwitterProvider
from .threads import ThreadsProvider

_fxtwitter = FxTwitterProvider()
_threads = ThreadsProvider()

PROVIDERS = {
    "fxtwitter": _fxtwitter,
    # Aliases: same API family, different hostnames.
    "vxtwitter": _fxtwitter,
    "fixupx": _fxtwitter,
    # Threads posts are fetched from threads.com page data (no login needed).
    "threads": _threads,
}

__all__ = ["ThreadProvider", "FxTwitterProvider", "ThreadsProvider", "PROVIDERS"]
