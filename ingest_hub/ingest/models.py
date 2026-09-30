"""Ingest data models."""
import dataclasses


@dataclasses.dataclass
class IngestResult:
    ok: bool
    job_id: str | None = None
    pk: int | None = None
    code: str | None = None
    media_type: int | None = None
    author_username: str | None = None
    collection_id: str | None = None
    collection_name: str | None = None
    collection_slug: str | None = None
    created_collection: bool = False
    already_existed: bool = False
    error: str | None = None
    dry_run: bool = False
    dry_run_data: dict | None = None
    reasoning: str | None = None
    # Social ingestion (X / Threads) extras — None for Instagram.
    platform: str | None = None          # "x" | "threads"
    post_count: int | None = None        # number of posts stored from the thread
    post_url: str | None = None          # canonical URL of the root post
