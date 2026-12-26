"""Heap pool (Stage 3): verified per-project Isabelle heaps built with
``isabelle build -b``, shareable by every REPL session of the owning task group.

Design (import-sync plan, internal working notes):
- Registry keyed by ``(task_group, project_dir, session_name)``: one directory can have several
  heaps, one per session of its ROOT. Entries carry root_dir, fingerprint (over the digests of the
  built sources), status (queued/building/ready/stale/failed), error, build_log_tail, built_at.
- One persisted JSON manifest per heap under ``Heap.STATE_DIR``
  (``<state_dir>/<group>/<project_hash>-<session>.json``); the registry is rebuilt from the
  manifests at startup. A build cut off by a restart comes back as ``failed`` (interrupted).
- ROOT strategy: a user-provided ROOT in the project dir wins (its first session unless one is
  named); otherwise a scratch ROOT is generated under
  ``<state_dir>/_roots/<group>/<project_hash>-<session>/``.
- Builds run in the background (heap_builds.py). There is one image file per session name on the
  server, so a name in use elsewhere is refused.
- Whether a heap is up to date is decided on every use by comparing the sources recorded in its
  build database with the files (heap_freshness.py); a stored ``stale`` binds nobody.

NOTE: the HTTP API has no authentication — task groups are namespace isolation
for workflow organization and accident-proofing, NOT a security boundary.
Input hardening (2026-09-22): ``task_group`` / ``session_name`` / image
``session`` / ``platform`` must be path-segment-safe identifiers, ``project``
must resolve under ``Heap.ALLOWED_ROOTS`` (constructor ``allowed_roots``
overrides, for tests), manifest and image paths are containment-checked before
any write/delete, and project sources are scanned for code-executing Isar
commands unless ``ISABELLE_ALLOW_ML_COMMANDS`` is set (``isabelle build``
executes them as the container user). See ``server.app.core.input_guards``.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from server.app.core.config import Heap, Server
from server.app.core.input_guards import (
    assert_within,
    find_code_execution,
    validate_project_path,
    validate_safe_name,
)
from server.app.core.logging import get_logger

from . import heap_freshness
from .heap_builds import ACTIVE, FAILED, READY, STALE, Build, HeapBuilds, Key, call, key_of
from .heap_disk import HeapDisk
from .heap_errors import (  # noqa: F401  (re-exported)
    HeapBuildFailed,
    HeapBuildInProgress,
    HeapCrossGroup,
    HeapInUse,
    HeapNameTaken,
    HeapNoSpace,
    HeapNotFound,
    HeapNotReady,
    HeapPoolError,
    HeapRejected,
)
from .heap_images import HeapImages
from .heap_sources import theory_files

logger = get_logger(__name__)

def default_isabelle() -> str:
    """`isabelle` launcher, resolved like the gateway: $ISABELLE_HOME (native) else /opt/isabelle."""
    return str(Path(os.environ.get("ISABELLE_HOME", "/opt/isabelle")) / "bin" / "isabelle")

_SESSION_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")


def _project_hash(project: str) -> str:
    return hashlib.sha256(project.encode("utf-8")).hexdigest()[:16]


def _default_session_name(project: Path) -> str:
    base = re.sub(r"[^A-Za-z0-9_]", "_", project.name)
    if not base or not base[0].isalpha():
        base = "Heap_" + base
    return base


class HeapPool(HeapBuilds, HeapImages, HeapDisk):
    """In-memory registry over persisted manifests; see module docstring."""

    def __init__(
        self,
        state_dir: Optional[str] = None,
        isabelle: Optional[str] = None,
        allowed_roots: Optional[List[str]] = None,
    ):
        self.state_dir = Path(state_dir or Heap.STATE_DIR)
        self.isabelle = isabelle or default_isabelle()
        # None → Heap.ALLOWED_ROOTS at check time (so env/monkeypatch applies).
        self.allowed_roots: Optional[List[str]] = list(allowed_roots) if allowed_roots else None
        self._entries: Dict[Key, Dict[str, Any]] = {}
        self._builds: Dict[Key, Build] = {}
        self._home_user: Optional[Any] = None  # None = unresolved; False = unavailable
        self._home: Optional[Any] = None  # same, for ISABELLE_HOME
        self._load_manifests()

    # ---------------------------------------------------------- persistence

    def _manifest_path(self, task_group: str, project: str, session_name: str) -> Path:
        # task_group is a path segment: validate + contain (defense in depth
        # behind the request-model validator — manifests are also loaded from
        # disk, and other callers may bypass the API layer).
        try:
            validate_safe_name(task_group, "task_group")
            validate_safe_name(session_name, "session_name")
            path = self.state_dir / task_group / f"{_project_hash(project)}-{session_name}.json"
            self.state_dir.mkdir(parents=True, exist_ok=True)
            assert_within(path, self.state_dir, "manifest path")
        except ValueError as e:
            raise HeapRejected(str(e)) from e
        return path

    def _check_inputs(self, task_group: str, project: str, session_name: Optional[str]) -> None:
        """Policy checks shared by build(): safe names + project under roots."""
        try:
            validate_safe_name(task_group, "task_group")
            if session_name is not None:
                validate_safe_name(session_name, "session_name")
            validate_project_path(project, self.allowed_roots)
        except ValueError as e:
            raise HeapRejected(str(e)) from e

    @staticmethod
    def _scan_for_code_execution(project: Path) -> None:
        """Refuse a project whose theories (recursively — a user ROOT may pull
        in subdirectories) contain ML / setup / file-IO commands, unless the
        server policy allows ML. `isabelle build` would execute them."""
        if Server.ALLOW_ML_COMMANDS:
            return
        for thy in sorted(project.rglob("*.thy")):
            try:
                text = thy.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            kw = find_code_execution(text)
            if kw is not None:
                raise HeapRejected(
                    f"{thy}: contains the code-executing command '{kw}'; heap builds "
                    "of such projects are disabled (ISABELLE_ALLOW_ML_COMMANDS=false)"
                )

    def _persist(self, entry: Dict[str, Any]) -> None:
        path = self._manifest_path(*key_of(entry))
        path.parent.mkdir(parents=True, exist_ok=True)
        new = path.with_suffix(".new")  # on a full disk the old record stays whole
        try:
            new.write_text(json.dumps(entry, indent=2), encoding="utf-8")
            new.replace(path)
        except OSError:
            logger.exception("heap record %s not written", path)
            new.unlink(missing_ok=True)

    def _load_manifests(self) -> None:
        if not self.state_dir.exists():
            return
        for path in sorted(self.state_dir.glob("*/*.json")):
            try:
                entry = json.loads(path.read_text(encoding="utf-8"))
                # A build that was queued or running when the server ended is interrupted.
                if entry.get("status") in ACTIVE:
                    entry["status"] = FAILED
                    entry["error"] = "the build was interrupted by a restart of the server"
                key = key_of(entry)
                self._entries[key] = entry
                if path != self._manifest_path(*key):  # named by the directory only, until 2026-12-26
                    path.rename(self._manifest_path(*key))
            except Exception:
                logger.exception("ignoring unreadable heap manifest %s", path)

    # ---------------------------------------------------------- read access

    def get(self, task_group: str, project: str,
            session_name: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """The heap of a directory. One directory can have several, one per session: then the name
        is needed."""
        found = [e for (g, p, s), e in self._entries.items()
                 if (g, p) == (task_group, project) and session_name in (None, s)]
        if len(found) > 1:
            names = ", ".join(sorted(e["session_name"] for e in found))
            raise HeapNotReady(f"directory {project} has several heaps in group {task_group!r}: "
                               f"{names}; name one of these sessions")
        return found[0] if found else None

    def find_by_session(self, task_group: str, session_name: str) -> Optional[Dict[str, Any]]:
        """The heap of this name; of several (older versions of a directory) the one whose image is
        on disk."""
        found = [e for (g, _, s), e in self._entries.items() if (g, s) == (task_group, session_name)]
        if len(found) > 1:
            found = [e for e in found if e["status"] in ACTIVE] or [
                e for e in found if heap_freshness.owns_image(e)] or found
        if len(found) > 1:
            raise HeapNotReady(
                f"group {task_group!r} has several heaps named {session_name} and none of them has "
                "its image on disk; build the one you want: "
                + "; ".join(call("isabelle_build_heap", e) for e in found))
        return found[0] if found else None

    def list(self, task_group: Optional[str] = None) -> List[Dict[str, Any]]:
        entries = [
            e for (g, _, _), e in self._entries.items()
            if task_group is None or g == task_group
        ]
        return sorted(entries, key=key_of)

    def groups(self) -> List[Dict[str, Any]]:
        by_group: Dict[str, List[Dict[str, Any]]] = {}
        for (g, _, _), e in self._entries.items():
            by_group.setdefault(g, []).append(e)
        return [
            {
                "task_group": g,
                "heap_count": len(entries),
                "ready": sum(1 for e in entries if e.get("status") == READY),
            }
            for g, entries in sorted(by_group.items())
        ]

    # ---------------------------------------------------------- build

    def _root_and_session(
        self, task_group: str, project: Path, session_name: Optional[str]
    ) -> Tuple[str, str, str]:
        """Returns (root_dir, session_name, root_text)."""
        user_root = project / "ROOT"
        if user_root.is_file():
            root_text = user_root.read_text(encoding="utf-8")
            name = session_name or next(iter(heap_freshness.root_entries(root_text)), "")
            if not name:
                raise HeapPoolError(f"{user_root}: no session in it; pass session_name")
            return str(project), name, root_text
        name = session_name or _default_session_name(project)
        if not _SESSION_NAME_RE.match(name):
            raise HeapRejected(f"invalid session name: {name!r}")
        theories = [p.stem for p in theory_files(project)]
        if not theories:
            raise HeapNotFound(f"{project}: no .thy files found")
        root_text = (
            f"session {name} = HOL +\n"
            f"  directories \"{project}\"\n"
            f"  theories\n"
            + "".join(f"    {t}\n" for t in theories)
        )
        root_dir = self.state_dir / "_roots" / task_group / f"{_project_hash(str(project))}-{name}"
        return str(root_dir), name, root_text

    def _prepare_build(
        self, task_group: str, project: str, session_name: Optional[str]
    ) -> Tuple[str, str, str, Dict[str, Optional[str]]]:
        """Check a build request: (root_dir, session name, ROOT text, digests of the sources)."""
        self._check_inputs(task_group, project, session_name)
        path = Path(project)
        if not path.is_dir():
            raise HeapNotFound(f"project dir not found: {project}")
        self._scan_for_code_execution(path)
        if session_name is None:  # the only heap of this directory keeps its name
            names = [s for (g, p, s) in list(self._entries) if (g, p) == (task_group, project)]
            session_name = names[0] if len(names) == 1 else None
        root_dir, name, root_text = self._root_and_session(task_group, path, session_name)
        if root_dir != project:  # a ROOT of ours: in the state dir
            Path(root_dir).mkdir(parents=True, exist_ok=True)
            root = Path(root_dir) / "ROOT"
            if not root.is_file() or root.read_text(encoding="utf-8") != root_text:
                # never half written: a running build of this heap may read it now
                new = root.with_name(f"ROOT.{uuid.uuid4().hex}")
                new.write_text(root_text, encoding="utf-8")
                new.replace(root)
        return root_dir, name, root_text, heap_freshness.snapshot(path)

    # ---------------------------------------------------------- session gate

    def resolve_for_session(
        self,
        task_group: str,
        heap_session: Optional[str] = None,
        project: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Resolve and gate a heap for session creation.

        Raises: HeapCrossGroup (403), HeapNotFound (404), HeapNotReady (422).
        Returns the entry (status ready, sources fresh).
        """
        entry = None
        if project is not None:
            entry = self.get(task_group, project, heap_session)
        if entry is None and heap_session is not None:
            entry = self.find_by_session(task_group, heap_session)
        if entry is None:
            raise self._no_heap(task_group, heap_session, project)
        name, status = entry["session_name"], entry["status"]
        head = f"heap {name} of group {task_group!r} (directory {entry['project']})"
        if status in ACTIVE:
            raise HeapNotReady(f"{head} is {status}. {self.view(entry)['message']}")
        if status == FAILED:
            raise HeapNotReady(f"{head} failed to build. Repair it, then call "
                               f"{call('isabelle_build_heap', entry)}. The errors:\n"
                               f"{(entry.get('error') or entry.get('build_log_tail') or '')[:4000]}")
        reason = heap_freshness.check(entry)
        entry["status"] = STALE if reason else READY
        if reason:
            raise HeapNotReady(f"{head} is stale: {reason}. Undo the change, or build the heap again: "
                               f"{call('isabelle_build_heap', entry)}")
        return entry

    def _no_heap(self, task_group: str, heap_session: Optional[str],
                 project: Optional[str]) -> HeapPoolError:
        """What a caller needs to know when its group has no such heap."""
        default = (" (the group used when no task_group is given)"
                   if task_group == Heap.DEFAULT_TASK_GROUP else "")
        elsewhere = [e for (g, p, s), e in self._entries.items() if g != task_group
                     and (s == heap_session if heap_session is not None else p == project)]
        if elsewhere:
            return HeapCrossGroup(
                f"heap {heap_session or project} belongs to another task group, not to "
                f"{task_group!r}{default}. Open the file with "
                + " or ".join(f"task_group={e['task_group']!r}, heap_session={e['session_name']!r} "
                              f"(built from {e['project']})" for e in elsewhere[:5]))
        own = ", ".join(f"{s} (directory {p})" for (g, p, s) in sorted(self._entries) if g == task_group)
        return HeapNotFound(
            f"no heap for group {task_group!r}{default} with heap_session={heap_session!r}, "
            f"project={project!r}. Heaps of this group: {own or 'none'}. Build it first: "
            f"isabelle_build_heap(task_group={task_group!r}, project={project or '<directory of its theories>'!r}"
            + (f", session_name={heap_session!r})" if heap_session else ")"))

    # ---------------------------------------------------------- deletion

    def _drop(self, key: Key) -> Optional[Dict[str, Any]]:
        """Forget a heap: its record, its manifest and the ROOT the server wrote for it."""
        entry = self._entries.pop(key, None)
        self._builds.pop(key, None)
        if entry is None:
            return None
        try:
            self._manifest_path(*key).unlink(missing_ok=True)
            root_dir = Path(entry.get("root_dir", ""))
            if root_dir != Path(entry["project"]) and root_dir.is_dir():
                (root_dir / "ROOT").unlink(missing_ok=True)
                root_dir.rmdir()
        except OSError:
            logger.exception("failed to remove the files of heap record %s", key)
        return entry

    def delete(self, task_group: str, project: str, session_name: Optional[str] = None) -> bool:
        entry = self.get(task_group, project, session_name)
        if entry is None:
            return False
        self._refuse_active(entry)
        self._drop(key_of(entry))
        if Heap.GC_IMAGES:
            self._delete_files(entry)
        return True

    def delete_group(self, task_group: str) -> int:
        """Delete all of a group's heap records. Live sessions keep their loaded
        heaps; new creation against the group is blocked (entries are gone)."""
        entries = [e for (g, _, _), e in list(self._entries.items()) if g == task_group]
        for e in entries:
            self._refuse_active(e)
        for e in entries:
            self.delete(*key_of(e))
        return len(entries)

    @staticmethod
    def _refuse_active(entry: Dict[str, Any]) -> None:
        if entry["status"] in ACTIVE:
            raise HeapBuildInProgress(f"a build is {entry['status']}, stop it first: "
                                      f"{call('isabelle_cancel_build', entry)}")
