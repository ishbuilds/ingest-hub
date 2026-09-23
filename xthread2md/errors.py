"""Error types for xthread2md."""


class XThread2MdError(Exception):
    """Base error for all xthread2md failures."""


class InvalidUrlError(XThread2MdError):
    """The supplied URL is not a recognizable X/Twitter post URL."""


class FetchError(XThread2MdError):
    """Something went wrong while fetching the post from the provider."""


class TweetNotFoundError(FetchError):
    """The post does not exist, is private, or was deleted."""


class NotionError(XThread2MdError):
    """The Notion API rejected the export request."""
