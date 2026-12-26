"""Request and response models of the heap pool (its own module: ``API_models.py`` sits at the
source-size gate)."""
from typing import List, Optional

from pydantic import BaseModel, Field, field_validator

from server.app.core.input_guards import validate_project_path

from .API_models import _opt_safe_name


class HeapBuildRequest(BaseModel):
    task_group: str = Field(description="Owning task group (required; namespace isolation).")
    project: str = Field(description="Absolute path of the project dir (theories = top-level .thy files).")
    session_name: Optional[str] = Field(
        default=None,
        description="Isabelle session name for the heap. Default: parsed from a "
                    "user-provided ROOT, else derived from the project dir name.",
    )
    replace: bool = Field(
        default=False,
        description="The session name belongs to an older heap of this task group, built from another "
                    "directory: replace that heap. Without it such a name is refused (409).",
    )

    check_task_group = field_validator("task_group")(classmethod(_opt_safe_name("task_group")))
    check_session_name = field_validator("session_name")(classmethod(_opt_safe_name("session_name")))

    @field_validator("project")
    @classmethod
    def _project_under_allowed_roots(cls, v: str) -> str:
        return validate_project_path(v)


class HeapCancelRequest(BaseModel):
    task_group: str
    project: str
    session_name: Optional[str] = Field(
        default=None, description="Needed when several builds of the directory are running.")


class HeapDeleteRequest(BaseModel):
    task_group: str
    project: str
    session_name: Optional[str] = Field(
        default=None, description="Needed when the directory has several heaps.")


class DiskSpace(BaseModel):
    """The volume that the heaps are on."""
    free_mb: float
    total_mb: float


class HeapDeleteResponse(BaseModel):
    deleted: str
    task_group: str
    project: str
    freed_mb: float
    disk: Optional[DiskSpace] = None


class HeapTheoryFile(BaseModel):
    path: str
    theory: Optional[str] = None
    sha1: Optional[str] = Field(default=None, description="Digest of the text the heap was built from.")
    sha256: str
    mtime: float


class HeapEntryResponse(BaseModel):
    task_group: str
    project: str
    session_name: str
    root_dir: str
    fingerprint: str
    state: str = Field(description="One of: queued | building | built | stale | failed.")
    message: str = Field(description="What the state means for the caller, and the next call.")
    status: str = Field(description="One of: queued | building | ready | stale | failed.")
    elapsed_s: Optional[float] = Field(
        default=None, description="Of a build: seconds so far (queued: in the queue), or in all.")
    theory: Optional[str] = Field(default=None, description="The theory a running build works on.")
    time_limit_s: Optional[float] = Field(default=None, description="The server stops a build after this.")
    changed_files: List[str] = Field(
        default_factory=list,
        description="Files changed since the heap was built, or since a running build was asked for.")
    error: Optional[str] = Field(
        default=None, description="Of a failed build: every error line and the return code.")
    built_at: Optional[float] = None
    built_by: Optional[str] = None
    build_log_tail: str = ""
    size_mb: float = Field(default=0.0, description="On disk: image, build database and logs.")


class HeapListResponse(BaseModel):
    heaps: List[HeapEntryResponse]
    disk: Optional[DiskSpace] = None


class HeapManifestResponse(HeapEntryResponse):
    """The full inspection record: what the heap was built from."""
    root_text: str
    theory_files: List[HeapTheoryFile]
    disk: Optional[DiskSpace] = None
