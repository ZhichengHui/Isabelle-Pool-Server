"""POST /api/v1/select_field: the session image to start on so that built theories are reused
(services/image_select.py). GET /api/v1/sessions/{id}/heap_changes: files of the session's heap that
changed since its prover started (services/heap_changes.py)."""
import asyncio
from typing import List, Optional

from fastapi import APIRouter
from pydantic import BaseModel, Field, field_validator

from server.app.core.config import Heap
from server.app.core.input_guards import validate_project_path
from server.app.core.logging import get_logger
from server.app.services import heap_advice
from server.app.services.heap_changes import changes
from server.app.services.image_select import selection

from ..deps import HeapPoolDep, LeasedSession

router = APIRouter(tags=["images"])
logger = get_logger(__name__)


class SelectFieldRequest(BaseModel):
    imports: List[str] = Field(default_factory=list)
    field: Optional[str] = None
    session_dirs: List[str] = Field(default_factory=list)
    task_group: Optional[str] = None
    # the heap the file is opened on: nothing is chosen, only what it lacks is reported (`note`)
    heap_session: Optional[str] = None

    @field_validator("session_dirs")
    @classmethod
    def _dirs(cls, v):
        return [validate_project_path(d) for d in v[:64]]


class SelectFieldResponse(BaseModel):
    field: Optional[str]
    # qualified imports the chosen image does not contain: the session loads them from source
    from_source: List[str] = Field(default_factory=list)
    # images that contain all of them but are out of date (their sources changed since the build)
    stale: List[str] = Field(default_factory=list)
    # the proposed field is itself out of date: the session cannot start on it
    field_stale: bool = False
    # theories of other sessions will be loaded from source: the warning, with the heap to use
    note: Optional[str] = None


@router.post("/api/v1/select_field", response_model=SelectFieldResponse)
async def select_field_endpoint(
    request: SelectFieldRequest, heap_pool: HeapPoolDep) -> SelectFieldResponse:
    group, dirs = request.task_group or Heap.DEFAULT_TASK_GROUP, tuple(request.session_dirs)

    def choose():
        if request.heap_session:
            chosen = {"field": request.heap_session, "stale": [], "field_stale": False,
                      "from_source": heap_advice.missing_in(request.heap_session, request.imports)}
        else:
            chosen = selection(request.imports, request.field, dirs,
                               heap_advice.own_heap_dirs(heap_pool, group))
        return {**chosen, "note": heap_advice.source_note(chosen, dirs, heap_pool, group)}

    sel = await asyncio.to_thread(choose)
    if sel["field"] != request.field or sel["stale"]:
        logger.info("select_field imports=%s proposed=%s chosen=%s stale=%s",
                    request.imports, request.field, sel["field"], sel["stale"])
    return SelectFieldResponse(**sel)


@router.get("/api/v1/sessions/{session_id}/heap_changes")
async def heap_changes_endpoint(session: LeasedSession):
    """``changed``: files of the session's heap that were edited since its prover started (the prover
    still has the old version), each ``{file, session}``; ``rebuilt``: the heap on disk contains the
    edits, so a new session would have them."""
    return await asyncio.to_thread(changes, getattr(session, "heap_baseline", None))
