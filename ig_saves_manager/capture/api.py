"""HTTP API handlers for capture."""
import asyncio

from starlette.requests import Request
from starlette.responses import JSONResponse

from ig_saves_manager.capture.config import INGEST_TOKEN
from ig_saves_manager.capture.state import DRY_RUN
from ig_saves_manager.collections import create_collection, get_by_name, list_collections
from ig_saves_manager.db import get_conn
from ig_saves_manager.ingest.pipeline import ingest_instagram_url
from ig_saves_manager.media.worker import process_post_media


def _check_auth(request: Request) -> bool:
    return request.headers.get("Authorization", "") == f"Bearer {INGEST_TOKEN}"


async def http_healthz(request: Request):
    return JSONResponse({"ok": True})


async def http_collections_get(request: Request):
    if not _check_auth(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    conn = get_conn()
    try:
        colls = list_collections(conn)
    finally:
        conn.close()
    return JSONResponse(
        {
            "collections": [
                {
                    "id": c["id"],
                    "name": c["name"],
                    "slug": c["slug"],
                    "is_system": c["is_system"],
                    "post_count": c["post_count"],
                }
                for c in colls
            ]
        }
    )


async def http_collections_post(request: Request):
    if not _check_auth(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    name = body.get("name")
    if not name or not str(name).strip():
        return JSONResponse({"error": "name required"}, status_code=400)
    conn = get_conn()
    try:
        existing = get_by_name(conn, name)
        if existing:
            return JSONResponse(
                {"id": existing["id"], "name": existing["name"], "slug": existing["slug"]},
                status_code=200,
            )
        try:
            coll = create_collection(conn, name)
            conn.commit()
        except ValueError as e:
            conn.rollback()
            return JSONResponse({"error": str(e)}, status_code=400)
        return JSONResponse(
            {"id": coll["id"], "name": coll["name"], "slug": coll["slug"]},
            status_code=201,
        )
    finally:
        conn.close()


async def _trigger_media_worker(post_pk: int) -> None:
    """Fire-and-forget media persistence after a successful ingest."""
    try:
        stats = await asyncio.to_thread(process_post_media, post_pk)
        print(
            f"[media] pk={post_pk} "
            f"uploaded={stats.images_uploaded} "
            f"skipped={stats.images_skipped_existing} "
            f"failures={stats.image_failures} "
            f"refreshes={stats.refreshes_succeeded}/{stats.refreshes_attempted}"
        )
    except Exception as exc:
        print(f"[media] pk={post_pk} worker error: {exc}")


async def http_ingest(request: Request):
    if not _check_auth(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    url = body.get("url")
    if not url:
        return JSONResponse({"error": "url required"}, status_code=400)

    collection_id = body.get("collection_id")
    collection_name = body.get("collection_name")
    create_coll = body.get("create_collection", False)
    dry = body.get("dry_run", DRY_RUN)

    result = await asyncio.to_thread(
        ingest_instagram_url,
        url,
        collection_id=collection_id,
        collection_name=collection_name,
        create_collection=create_coll,
        source="api",
        dry_run=dry,
    )
    if result.ok and not result.dry_run and result.pk:
        asyncio.create_task(_trigger_media_worker(result.pk))

    if not result.ok:
        err = result.error or "Unknown error"
        if "Could not read" in err or "Unknown collection" in err:
            return JSONResponse({"ok": False, "error": err, "dry_run": result.dry_run}, status_code=400)
        return JSONResponse({"ok": False, "error": err, "dry_run": result.dry_run}, status_code=502)

    resp = {
        "ok": True,
        "job_id": result.job_id,
        "pk": result.pk,
        "code": result.code,
        "already_existed": result.already_existed,
        "created_collection": result.created_collection,
        "dry_run": result.dry_run,
        "collection": {
            "id": result.collection_id,
            "name": result.collection_name,
            "slug": result.collection_slug,
        },
    }
    if result.dry_run:
        resp["dry_run_data"] = result.dry_run_data
    return JSONResponse(resp)
