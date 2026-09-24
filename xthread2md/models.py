"""Data model: Author, MediaItem, Tweet, Thread."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional


@dataclass
class Author:
    name: str
    screen_name: str
    avatar_url: Optional[str] = None
    verified: bool = False
    platform: str = "x"  # "x" | "threads"

    @property
    def profile_url(self) -> str:
        if self.platform == "threads":
            return "https://www.threads.com/@" + self.screen_name
        return "https://x.com/" + self.screen_name

    def to_dict(self) -> Dict:
        return {
            "name": self.name,
            "screen_name": self.screen_name,
            "avatar_url": self.avatar_url,
            "verified": self.verified,
            "platform": self.platform,
            "profile_url": self.profile_url,
        }


@dataclass
class MediaItem:
    kind: str  # "photo" | "video" | "gif" | "other"
    url: str
    thumbnail_url: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None
    duration: Optional[float] = None  # seconds, for video/gif

    def to_dict(self) -> Dict:
        return {
            "kind": self.kind,
            "url": self.url,
            "thumbnail_url": self.thumbnail_url,
            "width": self.width,
            "height": self.height,
            "duration": self.duration,
        }


@dataclass
class Tweet:
    """A single post. ``text`` is already Markdown (mentions/URLs linkified)."""

    id: str
    url: str
    author: Author
    created_at: Optional[datetime]
    text: str
    media: List[MediaItem] = field(default_factory=list)
    likes: int = 0
    reposts: int = 0
    replies: int = 0
    views: int = 0
    lang: Optional[str] = None
    quote: Optional["Tweet"] = None

    def to_dict(self) -> Dict:
        return {
            "id": self.id,
            "url": self.url,
            "author": self.author.to_dict(),
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "text": self.text,
            "media": [m.to_dict() for m in self.media],
            "likes": self.likes,
            "reposts": self.reposts,
            "replies": self.replies,
            "views": self.views,
            "lang": self.lang,
            "quote": self.quote.to_dict() if self.quote else None,
        }


@dataclass
class Thread:
    """One or more posts, ordered root-first."""

    tweets: List[Tweet]
    source_url: str

    @property
    def root(self) -> Tweet:
        return self.tweets[0]

    @property
    def author(self) -> Author:
        return self.tweets[0].author

    def __len__(self) -> int:
        return len(self.tweets)

    def to_dict(self) -> Dict:
        return {
            "source_url": self.source_url,
            "tweet_count": len(self.tweets),
            "tweets": [t.to_dict() for t in self.tweets],
        }
