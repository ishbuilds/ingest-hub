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
