"""Background media persistence trigger shared by every capture ingest path."""
import asyncio

from ig_saves_manager.media.worker import process_post_media


# asyncio only holds weak references to tasks, so a fire-and-forget task can be
# garbage collected mid-run. Keeping strong references until completion is what
# guarantees the download actually finishes.
_pending_tasks: set[asyncio.Task] = set()


async def _trigger_media_worker(post_pk: int) -> None:
    """Download and upload media for one post, logging the outcome."""
    try:
        stats = await asyncio.to_thread(process_post_media, post_pk)
        print(
            f"[media] pk={post_pk} "
            f"uploaded={stats.images_uploaded} "
            f"skipped={stats.images_skipped_existing} "
            f"failures={stats.image_failures} "
            f"refreshes={stats.refreshes_succeeded}/{stats.refreshes_attempted}",
            flush=True,
        )
    except Exception as exc:
        print(f"[media] pk={post_pk} worker error: {exc}", flush=True)


def schedule_media(result) -> None:
    """Schedule the media worker for a successful non-dry-run ingest result."""
    if not (result.ok and not result.dry_run and result.pk):
        return
    task = asyncio.create_task(_trigger_media_worker(result.pk))
    _pending_tasks.add(task)
    task.add_done_callback(_pending_tasks.discard)
