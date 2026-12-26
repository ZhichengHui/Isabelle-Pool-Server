"""Errors of the heap pool, each with its HTTP status (mapped in main.py)."""
from __future__ import annotations


class HeapPoolError(Exception):
    """Base error for heap-pool operations."""
    status_code = 500


class HeapNotFound(HeapPoolError):
    status_code = 404


class HeapCrossGroup(HeapPoolError):
    """The named heap exists, but in another task group (isolation rule)."""
    status_code = 403


class HeapBuildInProgress(HeapPoolError):
    status_code = 409


class HeapNotReady(HeapPoolError):
    """Entry exists but is building/failed/stale — not usable for sessions."""
    status_code = 422


class HeapBuildFailed(HeapPoolError):
    status_code = 500


class HeapNameTaken(HeapPoolError):
    """Another heap has this session name; there is one image file per name on the server."""
    status_code = 409


class HeapInUse(HeapPoolError):
    """An open file, another heap or a running build uses the heap: it is not deleted."""
    status_code = 409


class HeapNoSpace(HeapPoolError):
    """The volume of the heaps has no room for the build."""
    status_code = 507


class HeapRejected(HeapPoolError):
    """Input refused by policy: unsafe name, project outside the allowed
    roots, path escaping its container, or code-executing Isar in the
    project sources (ISABELLE_ALLOW_ML_COMMANDS=false)."""

    status_code = 422
