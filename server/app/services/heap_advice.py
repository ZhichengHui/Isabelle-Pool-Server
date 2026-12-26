"""What a session start needs to know about heaps of the heap pool, and what to tell the client.

An image is found on disk by its name, but Isabelle starts on it only when it knows the directory
of its ROOT. For a heap of the pool the server knows it (`own_heap_dirs`). `source_note` warns when
the imports of a file make a session check theories of other sessions from source although a heap
holds them, and names that heap; `undefined_session_hint` explains a start that failed."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Set

from server.app.services import image_select

_SESSION_RE = re.compile(r"(?m)^\s*session\s+\"?([A-Za-z][A-Za-z0-9_\-]*)\"?")
_SHOWN = 8


def own_heap_dirs(heap_pool: Any, task_group: str) -> Dict[str, str]:
    """Heap name -> its ROOT directory, for the heaps of the group (of several with one name the
    one built last: the image file is its). Also one that is being built again: its directory is
    known, and Isabelle says whether the image on disk is usable."""
    return {e["session_name"]: e["root_dir"] for e in sorted(
        _entries(heap_pool, task_group), key=lambda e: e.get("built_at") or 0) if e.get("root_dir")}


def _entries(heap_pool: Any, task_group: Optional[str] = None) -> List[Dict[str, Any]]:
    return heap_pool.list(task_group) if heap_pool is not None else []


def foreign_groups(heap_pool: Any, task_group: str) -> Dict[str, str]:
    """Heap name -> the other group that has it, for heaps the group itself does not have. Also one
    that is being built or failed: the open with that group says so, and what to do."""
    own = {e["session_name"] for e in _entries(heap_pool, task_group)}
    return {e["session_name"]: e["task_group"] for e in _entries(heap_pool)
            if e["task_group"] != task_group and e["session_name"] not in own}


def _open_with(name: str, group: str) -> str:
    return (f"{name} is a heap of task group {group}: open the file with "
            f"task_group={group!r}, heap_session={name!r}")


def undefined_session_hint(message: str, heap_pool: Any, task_group: Optional[str]) -> str:
    """For a start that failed because Isabelle does not know a session: who has it, else ""."""
    if "Undefined session" not in message:
        return ""
    foreign = foreign_groups(heap_pool, task_group or "")
    return "".join(f"\n{_open_with(n, g)}." for n, g in sorted(foreign.items())
                   if re.search(rf"Undefined session.*\"{re.escape(n)}\"", message))


def _defined_in(dirs: Sequence[str]) -> Set[str]:
    names: Set[str] = set()
    for d in dirs:
        try:
            with open(f"{d}/ROOT", encoding="utf-8") as f:
                names.update(_SESSION_RE.findall(f.read()))
        except OSError:
            continue
    return names


def missing_in(heap: str, imports: Sequence[str]) -> List[str]:
    """The qualified imports that the image `heap` does not contain; [] when there is no such image."""
    imgs = image_select.images()
    have = image_select.theories(heap, imgs) if heap in imgs else None
    return [] if have is None else sorted(image_select.qualified(imports) - have)


def source_note(sel: Dict[str, Any], dirs: Sequence[str], heap_pool: Any, task_group: str
                ) -> Optional[str]:
    """The warning for a session that will check theories of other sessions from source, with the
    heap to use. `sel`: as image_select.selection. The project's own sessions (`dirs`) are meant to
    be checked from source and are left out."""
    own = _defined_in(dirs)
    names = [t for t in sel["from_source"] if t.split(".", 1)[0] not in own]
    if not names or sel["field_stale"]:  # stale: the session does not start, the error says why
        return None
    listed = ", ".join(names[:_SHOWN]) + (f" and {len(names) - _SHOWN} more" if names[_SHOWN:] else "")
    text = (f"The heap {sel['field'] or 'HOL'} that this file starts on does not contain these imports: "
            f"{listed}. They and everything they import are loaded from source, which can take "
            "minutes to hours for a framework. ")
    imgs = image_select.images()
    in_pool = {e["session_name"]: e for e in sorted(  # the group's own entry wins, then the newest
        (e for e in _entries(heap_pool) if e.get("built_at")),
        key=lambda e: (e["task_group"] == task_group, e["built_at"]))}
    wanted = set(names)
    holders = {n: wanted & image_select.theories(n, imgs) for n in imgs}
    full = [n for n in holders if holders[n] == wanted]
    for n in full:  # `stale` also holds heaps of other groups: Isabelle does not know their directory
        if n in in_pool and (n not in sel["stale"] or in_pool[n]["task_group"] != task_group):
            return (text + "Close the file and use the heap that has them: "
                    + _open_with(n, in_pool[n]["task_group"]) + ".")
    if full:
        size = {n: len(image_select.theories(n, imgs)) for n in full}
        best = min(full, key=lambda n: size[n])
        if best in sel["stale"]:
            return text + (f"The heap {best} contains them but cannot be used: it is out of date (a source "
                           "changed after it was built), or the server does not know its ROOT directory. "
                           "Rebuild it (isabelle_build_heap) and open the file again.")
        return text + (f"The heap {best} contains them: build your heap on it (`session NAME = {best} +` in "
                       "its ROOT, isabelle_build_heap) and open the file with heap_session=NAME.")
    best = max(holders, key=lambda n: (len(holders[n]), -len(image_select.theories(n, imgs))), default=None)
    if best is None or not holders[best]:
        return text + ("No built heap contains them: build one with them (isabelle_build_heap) and open "
                       "the file with heap_session.")
    rest = ", ".join(sorted(wanted - holders[best])[:_SHOWN])
    if best in in_pool:
        e = in_pool[best]
        return text + (f"No single heap contains all of them; {best} (task group {e['task_group']}, built from "
                       f"{e['project']}) contains the most (not: {rest}). Build one heap with all of them: "
                       "one ROOT that lists these theories and the others (isabelle_build_heap), then open "
                       "the file with heap_session.")
    return text + (f"No single heap contains all of them; {best} contains the most (not: {rest}). Build a heap "
                   f"on it that adds the others (`session NAME = {best} +` in its ROOT, isabelle_build_heap) "
                   "and open the file with heap_session=NAME.")
