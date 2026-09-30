"""Media worker data models."""
from dataclasses import dataclass


@dataclass
class MediaStats:
    posts_seen: int = 0
    resources_seen: int = 0
    images_uploaded: int = 0
    images_skipped_existing: int = 0
    image_failures: int = 0
    media_skipped: int = 0
    refreshes_attempted: int = 0
    refreshes_succeeded: int = 0
    video_placeholders_written: int = 0
    videos_skipped_existing: int = 0
    db_updates: int = 0
    sleeps_applied: int = 0
    sleep_total_seconds: float = 0.0
