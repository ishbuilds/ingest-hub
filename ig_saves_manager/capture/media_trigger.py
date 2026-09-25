"""Background media persistence trigger shared by every capture ingest path."""
import asyncio

from ig_saves_manager.media.worker import process_post_media
from ig_saves_manager.media.social_worker import process_social_media


# asyncio only holds weak references to tasks, so a fire-and-forget task can be
# garbage collected mid-run. Keeping strong references until completion is what
# guarantees the download actually finishes.
_pending_tasks: set[asyncio.Task] = set()


async def _trigger_media_worker(post_pk: int, progress=None) -> None:
    """Download and upload media for one post, logging the outcome."""
    if progress is not None:
        progress.notify("downloading_media")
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
        if progress is not None:
            await progress.append(_summarize(stats))
    except Exception as exc:
        print(f"[media] pk={post_pk} worker error: {exc}", flush=True)
        if progress is not None:
            await progress.append("⚠️ Image download failed")


def _summarize(stats) -> str:
    """One-line user-facing summary of a media worker run."""
    if stats.images_uploaded:
        return f"🖼 Saved {stats.images_uploaded} image(s)"
    if stats.images_skipped_existing:
        return "🖼 Image already saved"
    if stats.image_failures:
        return "⚠️ Could not download the image"
    return "🖼 No image to save"


def schedule_media(result, progress=None) -> None:
    """Schedule the media worker for a successful non-dry-run ingest result."""
    if not (result.ok and not result.dry_run and result.pk):
        return
    task = asyncio.create_task(_trigger_media_worker(result.pk, progress))
    _pending_tasks.add(task)
    task.add_done_callback(_pending_tasks.discard)


async def _trigger_social_media_worker(
    platform: str, thread_root_id: str, progress=None
) -> None:
    """Download and upload images for a social post thread."""
    if progress is not None:
        progress.notify("downloading_media")
    try:
        stats = await asyncio.to_thread(
            process_social_media, platform, thread_root_id
        )
        print(
            f"[social-media] {platform}:{thread_root_id} "
            f"uploaded={stats.images_uploaded} "
            f"skipped={stats.images_skipped_existing} "
            f"failures={stats.image_failures}",
            flush=True,
        )
        if progress is not None:
            await progress.append(_summarize(stats))
    except Exception as exc:
        print(
            f"[social-media] {platform}:{thread_root_id} worker error: {exc}",
            flush=True,
        )
        if progress is not None:
            await progress.append("⚠️ Image download failed")


def schedule_social_media(
    result, progress=None
) -> None:
    """Schedule the social media worker for a successful, non-dry-run social ingest.

    Images are downloaded and uploaded to Storj; videos stay as CDN URLs.
    Failed and dry-run requests are never scheduled.
    """
    if not (result.ok and not result.dry_run and getattr(result, "platform", None) and getattr(result, "code", None)):
        return
    task = asyncio.create_task(
        _trigger_social_media_worker(result.platform, result.code, progress)
    )
    _pending_tasks.add(task)
    task.add_done_callback(_pending_tasks.discard)
