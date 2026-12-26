"""Heap pool (Stage 3): verified per-project heaps + task-group tenancy.

Task groups are namespace isolation / accident-proofing, NOT a security
boundary. Hardening (2026-09-22): task_group / session / platform path
segments are validated (422), `project` must live under
ISABELLE_HEAP_POOL_ALLOWED_ROOTS (422), and the DESTRUCTIVE admin endpoints (delete
heap, delete image, delete group) require X-Admin-Token; build stays open, and so does
POST /heaps/delete, with which a group deletes a heap of its own that nothing uses.
Project paths contain slashes, so manifest/delete use a `:path` converter:
GET /api/v1/heaps/alpha//tmp/hp1 (note the doubled slash).

Registration order matters: `/heaps/available` and `/heaps/images/{session}`
are declared before the generic `/heaps/{task_group}/{project:path}` routes.
"""
import asyncio
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query

from server.app.core.config import Heap
from server.app.core.logging import get_logger, logging_context
from server.app.dependencies import get_heap_pool, get_session_manager
from server.app.services.heap_files import disk
from server.app.services.heap_pool import HeapNotFound
from server.app.services.session_manager import SessionManager

from ..deps import HeapPoolDep, require_admin_token, safe_segment
from ..schemas.API_models import (
    AvailableHeapsResponse,
    HeapGroupInfo,
    HeapGroupsResponse,
)
from ..schemas.heap_models import (
    HeapBuildRequest,
    HeapCancelRequest,
    HeapDeleteRequest,
    HeapDeleteResponse,
    HeapEntryResponse,
    HeapListResponse,
    HeapManifestResponse,
    HeapTheoryFile,
)
from ..serializers import heap_entry_response

router = APIRouter(tags=["heaps"])
logger = get_logger(__name__)


@router.post("/api/v1/heaps/build", response_model=HeapEntryResponse)
async def build_heap(
    request: HeapBuildRequest,
    heap_pool=Depends(get_heap_pool),
    session_manager: SessionManager = Depends(get_session_manager),
):
    """Build or rebuild a heap; build passing IS the verification gate. The build runs in the
    background: this answers after at most Heap.BUILD_WAIT_S with its `state` (queued | building |
    built | failed). The same request again goes on waiting for that build. 409 when another heap
    has the session name; 507 when the disk has no room; 503 (Retry-After) while the memory gate has no room for a build process."""
    with logging_context():
        logger.info("heap build requested group=%s project=%s", request.task_group, request.project)
        # Order: schema validation (done) -> join a build that is there -> memory gate (503) ->
        # build, so a request for a running build gets its answer under pressure too.
        args = (request.task_group, request.project, request.session_name)
        entry = await asyncio.to_thread(heap_pool.pending, *args)
        if entry is None:
            await asyncio.to_thread(session_manager.require_memory_for_build, "heap")
            entry = await heap_pool.start_build(
                *args, built_by=request.task_group, replace=request.replace)
        await heap_pool.wait(entry, Heap.BUILD_WAIT_S)
        return heap_entry_response(await asyncio.to_thread(heap_pool.view, entry))


@router.post("/api/v1/heaps/cancel", response_model=HeapEntryResponse)
async def cancel_heap_build(request: HeapCancelRequest, heap_pool: HeapPoolDep):
    """Stop a queued or running heap build with all its processes. 404 when none is running."""
    with logging_context():
        entry = await heap_pool.cancel_build(request.task_group, request.project, request.session_name)
        view = await asyncio.to_thread(heap_pool.view, entry)
        return heap_entry_response({**view, "message": f"The build was {entry['error']}."})


@router.post("/api/v1/heaps/delete", response_model=HeapDeleteResponse)
async def delete_unused_heap(request: HeapDeleteRequest, heap_pool: HeapPoolDep):
    """Delete a heap of the task group with its files. 409, naming what uses it, while an open
    session, another heap or a running build needs it. Only heaps built through the pool."""
    with logging_context():
        return await asyncio.to_thread(
            heap_pool.delete_unused, request.task_group, request.project, request.session_name)


@router.get("/api/v1/heaps", response_model=HeapListResponse)
async def list_heaps(heap_pool: HeapPoolDep, task_group: Optional[str] = Query(None)):
    """Pool listing; omit task_group to list all groups (admin)."""
    with logging_context():
        views = await asyncio.to_thread(
            lambda: [heap_pool.view(e) for e in heap_pool.list(task_group)])
        return HeapListResponse(heaps=[heap_entry_response(v) for v in views],
                                disk=await asyncio.to_thread(disk))


@router.get("/api/v1/heaps/available", response_model=AvailableHeapsResponse)
async def list_available_heaps(heap_pool: HeapPoolDep):
    """Admin: every heap image on disk — base session images (user-built, e.g.
    HOL-Analysis, and distribution ones, origin user/distribution) plus
    pool-built images (origin pool). The pool listing above only covers
    pool-built heaps; this is the full "what can sessions start from" view."""
    with logging_context():
        return AvailableHeapsResponse(heaps=heap_pool.list_available_heaps())


@router.get("/api/v1/heaps/{task_group}/{project:path}", response_model=HeapManifestResponse)
async def get_heap_manifest(task_group: str, project: str, heap_pool: HeapPoolDep,
                            session_name: Optional[str] = Query(None)):
    """Full manifest: theory files with their digests, ROOT text, fingerprint,
    state, log tail (of a running build: the live log). `session_name` is needed
    when the directory has several heaps. The project path follows the group segment verbatim
    (`:path` converter) — e.g. /api/v1/heaps/alpha//tmp/hp1."""
    with logging_context():
        safe_segment(task_group, "task_group")
        entry = heap_pool.get(task_group, project, session_name)
        if entry is None:
            raise HTTPException(
                status_code=404,
                detail=f"no heap for group {task_group!r} project {project!r}",
            )
        entry = await asyncio.to_thread(heap_pool.view, entry)
        return HeapManifestResponse(
            **heap_entry_response(entry).model_dump(),
            root_text=entry.get("root_text", ""),
            theory_files=[HeapTheoryFile(**f) for f in entry.get("theory_files", [])],
            disk=await asyncio.to_thread(disk),
        )


@router.delete("/api/v1/heaps/images/{session}")
async def delete_heap_image(
    session: str,
    platform: Optional[str] = Query(None),
    x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token"),
    heap_pool=Depends(get_heap_pool),
):
    """Admin (X-Admin-Token): delete a base heap image from the USER heaps dir
    (frees disk). Distribution images can never be deleted through this path.
    Declared before the generic {task_group}/{project} DELETE so `images` wins."""
    with logging_context():
        require_admin_token(x_admin_token)
        safe_segment(session, "session")
        if platform is not None:
            safe_segment(platform, "platform")
        try:
            result = heap_pool.delete_heap_image(session, platform)
        except HeapNotFound as e:
            raise HTTPException(status_code=404, detail=str(e))
        logger.warning("heap image deleted via admin token session=%s platform=%s", session, platform)
        return result


@router.delete("/api/v1/heaps/{task_group}/{project:path}")
async def delete_heap(
    task_group: str,
    project: str,
    session_name: Optional[str] = Query(None),
    x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token"),
    heap_pool=Depends(get_heap_pool),
):
    """Admin (X-Admin-Token): remove the heap record (manifest + scratch ROOT).
    The heap image under ~/.isabelle/heaps is GC'd when unreferenced; live
    sessions are unaffected."""
    with logging_context():
        require_admin_token(x_admin_token)
        safe_segment(task_group, "task_group")
        if not heap_pool.delete(task_group, project, session_name):
            raise HTTPException(
                status_code=404,
                detail=f"no heap for group {task_group!r} project {project!r}",
            )
        return {"deleted": True, "task_group": task_group, "project": project}


@router.get("/api/v1/heap_groups", response_model=HeapGroupsResponse)
async def list_heap_groups(heap_pool: HeapPoolDep):
    with logging_context():
        return HeapGroupsResponse(
            groups=[HeapGroupInfo(**g) for g in heap_pool.groups()]
        )


@router.delete("/api/v1/heap_groups/{group}")
async def delete_heap_group(
    group: str,
    x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token"),
    heap_pool=Depends(get_heap_pool),
):
    """Admin (X-Admin-Token): delete all of a group's heap records. Does NOT
    kill live sessions (they keep their loaded heaps); blocks new session
    creation against it."""
    with logging_context():
        require_admin_token(x_admin_token)
        safe_segment(group, "task_group")
        removed = heap_pool.delete_group(group)
        logger.warning("heap group deleted via admin token group=%s removed=%s", group, removed)
        return {"deleted": removed, "task_group": group}
