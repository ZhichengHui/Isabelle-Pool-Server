"""The disk space of the heaps: what each one takes, whether a build has room, what a failed build
leaves behind, and the deletion of a heap by the group that built it.

Isabelle removes the image, the database and the log of a session when it builds it again, so a
rebuilt heap takes its space once. What stays is every heap under a name that is no longer built,
stale or not: only its group can say that it is not needed any more (`delete_unused`)."""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from server.app.core.logging import get_logger

from . import heap_freshness
from .heap_builds import ACTIVE, FAILED, Key, call, key_of
from .heap_errors import HeapInUse, HeapNoSpace, HeapNotFound
from .heap_files import disk, heap_files, images, images_below, parents, remove, size_mb
from .heap_sources import heap_theories, session_files

logger = get_logger(__name__)

MIN_FREE_MB = 64  # no build starts with less: even a small heap on HOL takes tens of MB
_FULL_MB = 8  # with less than this left, a build that failed has run out of space
_NO_SPACE = re.compile(r"No space left on device|ENOSPC|disk is full|SQLITE_FULL|Disk quota exceeded", re.I)


class HeapDisk:
    """Mixin of HeapPool."""

    _entries: Dict[Key, Dict[str, Any]]
    # the sessions somebody has open: {"field", "label", "leased", ...} (main.py)
    open_sessions: Callable[[], List[Dict[str, Any]]] = staticmethod(lambda: [])

    # ------------------------------------------------------------ what uses a heap

    def _users(self, name: str) -> List[str]:
        """What uses the image `name` now, each with the call that ends the use."""
        imgs = images()
        found = []
        for s in self.open_sessions():
            field = s.get("field") or ""
            if s.get("leased") and (field == name or field in imgs and name in images_below(field, imgs)):
                label = str(s.get("label") or s.get("session_id"))
                found.append(f"the open file {label} (isabelle_close(file_path={label!r}, destroy=True))"
                             if label.startswith("/") else f"the session {label} (isabelle_release_idle())")
        for other in sorted(imgs):
            if other != name and name in images_below(other, imgs):
                entry = next((e for e in self._entries.values() if e["session_name"] == other), None)
                found.append(f"the heap {other}, which is built on it" + (
                    f" ({call('isabelle_delete_heap', entry)})" if entry else ""))
        for entry in self._entries.values():
            if entry["status"] in ACTIVE and f" {name} " in heap_freshness.root_entries(
                    entry.get("root_text", "")).get(entry["session_name"], "").replace('"', ""):
                found.append(f"the build of {entry['session_name']} ({call('isabelle_cancel_build', entry)})")
        return found

    @staticmethod
    def _foreign(entry: Dict[str, Any]) -> bool:
        """The image of this name on disk was not built for `entry`: never touch it."""
        theories = heap_theories(entry["session_name"])
        return bool(theories) and not heap_freshness.owns_image(entry, theories)

    def _delete_files(self, entry: Dict[str, Any]) -> float:
        """The heap's files, once its record is gone; MB freed."""
        name = entry["session_name"]
        if self._foreign(entry) or any(e["session_name"] == name for e in self._entries.values()):
            logger.info("the image %s is not this heap's: kept", name)
            return 0.0
        return remove(heap_files(name))

    # ------------------------------------------------------------ deletion by the group

    def delete_unused(self, task_group: str, project: str,
                      session_name: Optional[str] = None) -> Dict[str, Any]:
        """Delete a heap of the group with its files; refused while something uses it."""
        entry = self.get(task_group, project, session_name)  # type: ignore[attr-defined]
        if entry is None:
            own = "; ".join(call("isabelle_delete_heap", e) for e in self.list(task_group))  # type: ignore[attr-defined]
            raise HeapNotFound(f"group {task_group!r} has no heap of directory {project}"
                               + (f" named {session_name}" if session_name else "")
                               + f". Heaps of this group: {own or 'none'}")
        self._refuse_active(entry)  # type: ignore[attr-defined]
        users = [] if self._foreign(entry) else self._users(entry["session_name"])
        if users:
            raise HeapInUse(f"heap {entry['session_name']} is in use, nothing was deleted. "
                            f"It is used by: {'; '.join(users)}")
        self._drop(key_of(entry))  # type: ignore[attr-defined]
        freed = self._delete_files(entry)
        logger.info("heap deleted group=%s project=%s session=%s freed=%.1f MB", *key_of(entry), freed)
        return {"deleted": entry["session_name"], "task_group": task_group, "project": project,
                "freed_mb": freed, "disk": disk()}

    # ------------------------------------------------------------ room for a build

    def _could_go(self, entry: Dict[str, Any]) -> str:
        """The other heaps of the group of `entry` that take space, those nothing uses first."""
        found: List[Tuple[bool, float, str]] = []
        for e in self.list(entry["task_group"]):  # type: ignore[attr-defined]
            if key_of(e) == key_of(entry) or e["status"] in ACTIVE or self._foreign(e):
                continue
            size = size_mb(e["session_name"])
            if size:
                users = self._users(e["session_name"])
                state = "" if e["status"] == FAILED or not heap_freshness.check(e) else ", out of date"
                found.append((bool(users), -size, f"{e['session_name']} ({size} MB{state}): " + (
                    f"in use by {'; '.join(users)}" if users else call("isabelle_delete_heap", e))))
        if not found:
            return ("This task group has no other heap that could be deleted: delete files of your own "
                    "on this volume, or build a heap with fewer theories.")
        return "Heaps of this task group that could go:\n" + "\n".join(t for _, _, t in sorted(found))

    def _require_space(self, entry: Dict[str, Any], before: Optional[Dict[str, Any]]) -> None:
        """Refuse a build that cannot fit. How large a new heap gets is not known before; but a build
        that ran out of space does so again unless there is more of it now."""
        now = disk()
        if now is None:
            return
        room = now["free_mb"] + (0 if self._foreign(entry) else size_mb(entry["session_name"]))
        entry["room_mb"] = round(room, 1)
        short = (before or {}).get("too_small_mb")
        if room < MIN_FREE_MB:
            why = f"a heap needs at least {MIN_FREE_MB} MB"
        elif short is not None and room < short + MIN_FREE_MB:
            why = f"the last build of this heap ran out of space with {short} MB"
        else:
            return
        raise HeapNoSpace(f"The heap {entry['session_name']} was not built: {room:.0f} MB are free for it, and "
                          f"{why}. {self._could_go(entry)}")

    # ------------------------------------------------------------ after a build

    def _after_build(self, build: Any, log: str, error: Optional[str]) -> Optional[str]:
        """Remove what a failed build left, add the heaps built below it to the records, and say
        when the disk was full. Returns the error to report."""
        entry = build.entry
        finished = set(re.findall(r"(?m)^Finished (\S+)", log))
        begun = set(re.findall(r"(?m)^(?:Building|Running) (\S+)", log))
        names = [entry["session_name"], *parents(entry["root_text"], entry["session_name"])]
        for name in names[1:]:
            if name in finished:
                self._add_built(entry, name)
        if not error:
            return None
        now = disk()
        full = bool(_NO_SPACE.search(log + error)) or (now is not None and now["free_mb"] < _FULL_MB)
        for name in names:
            if name in begun - finished:  # Isabelle removed the old files: these are of this build
                remove(heap_files(name))
        if not full:
            return error
        entry["too_small_mb"] = entry.get("room_mb")
        return (f"The disk is full: this build had {entry.get('room_mb')} MB and needed more. What it wrote of "
                f"the heap was removed. {self._could_go(entry)}\n{error}")

    def _add_built(self, target: Dict[str, Any], name: str) -> None:
        """Record a heap that Isabelle built because `target` is built on it: it takes space, and its
        group can use and delete it like any other."""
        key = (target["task_group"], target["project"], name)
        old = self._entries.get(key)
        if old is not None and old["status"] in ACTIVE:
            return
        files = session_files(name, Path(target["project"]), [])
        if files:
            entry = {**target, "session_name": name, "theory_files": files, "status": "ready", "error": None,
                     "built_at": time.time(), "build_log_tail": "", "elapsed_s": None}
            self._entries[key] = entry
            self._persist(entry)  # type: ignore[attr-defined]
