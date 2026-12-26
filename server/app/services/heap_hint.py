"""The hint for files that were checked from source again without a change (source_checks.py): the
facts, and the exact call that opens the file on a heap that has them, or that builds one."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from server.app.services import heap_changes, heap_freshness, image_select
from server.app.services.heap_builds import ACTIVE, FAILED, call
from server.app.services.heap_sources import heap_theories

_SHOWN = 12
Files = List[Dict[str, Any]]


def _base(theory: str) -> str:
    return theory.rpartition(".")[2]


def _nth(n: int) -> str:
    end = "th" if n % 100 in (11, 12, 13) else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{end} time"


def _listed(items: Sequence[str]) -> str:
    return ", ".join(items[:_SHOWN]) + (f" and {len(items) - _SHOWN} more" if items[_SHOWN:] else "")


def _in_heap(name: str) -> Tuple[Dict[str, str], Set[str]]:
    """What the image `name` and the images below it contain: file -> theory name for the files
    that are as they were built, and all theory names."""
    imgs = image_select.images()
    files: Dict[str, str] = {}
    for layer in {name, *(layer for layer, _ in heap_changes.built_sources(name).values())}:
        for t in heap_theories(layer) or []:
            if heap_changes.file_digest(t["path"]) == t["sha1"]:
                files[os.path.realpath(t["path"])] = t["theory"]
    return files, image_select.theories(name, imgs) if name in imgs else set()


def _usable_heap(files: Files, heap_pool: Any, group: str) -> Optional[Tuple[Dict[str, Any], Dict[str, str]]]:
    """The heap of the group, up to date, that contains all `files`: (entry, file -> its theory name
    there); of several the one with the fewest theories."""
    found = []
    for entry in heap_pool.list(group):
        if entry["status"] in (*ACTIVE, FAILED) or heap_freshness.check(entry):
            continue
        built, theories = _in_heap(entry["session_name"])
        names = {f["file"]: f["theory"] if f["theory"] in theories else
                 built.get(os.path.realpath(f["file"]), "") for f in files}
        if all(names.values()):
            found.append((len(theories), entry["session_name"], entry, names))
    return min(found, key=lambda x: x[:2])[2:] if found else None


def _imports_to_change(names: Dict[str, str], listed: Dict[str, Any], path: str) -> str:
    """Which imports in files outside the heap must name the heap's theories: an import by path or
    by another session's name is checked from source whatever heap the file is opened on. One that
    another import brings along is better left out: a theory that the task gives (outside the
    project) may be refused under the name of a heap."""
    now = {f["file"]: f["theory"] for f in listed["files"]}
    direct = {f["file"]: f["imports"] for f in listed["files"]}

    def below(file: str) -> Set[str]:
        found: Set[str] = set()
        todo = list(direct.get(file, ()))
        while todo:
            f = todo.pop()
            if f not in found:
                found.add(f)
                todo.extend(direct.get(f, ()))
        return found

    parts = []
    for importer, imports in [(path, listed["imports"])] + [
            (f["file"], f["imports"]) for f in listed["files"] if f["file"] not in names]:
        brought = {i: a for a in imports if a in names for i in below(a)}
        change = [f'"{names[i]}" for {_base(names[i])}' for i in imports
                  if i in names and names[i] != now[i] and i not in brought]
        drop = [f"{_base(names[i])} ({_base(names[brought[i]])} imports it)" for i in imports
                if i in names and names[i] != now[i] and i in brought]
        if change or drop:
            parts.append(f"in {importer} " + " and ".join(
                (["import " + _listed(change)] if change else [])
                + (["leave out the import of " + _listed(drop)] if drop else [])))
    return "; ".join(parts)


def _open_call(path: str, group: str, heap: str) -> str:
    return f"isabelle_open(file_path={path!r}, task_group={group!r}, heap_session={heap!r})"


def _then(imports: str) -> str:
    return f" and, because only theories imported by their name in the heap come from it, {imports}" if imports else ""


def _own(files: Files, session_dirs: Sequence[str]) -> Tuple[Files, Files]:
    """(files of the agent, theories of library sessions). The agent's: without a session, or of a
    session that a ROOT of the file's project defines."""
    project: Set[str] = set()
    for d in session_dirs:
        project.update(_root_sessions(d))
    own = [f for f in files if f["theory"].rpartition(".")[0] in {"", "Draft", *project}]
    return own, [f for f in files if f not in own]


def _root_sessions(directory: str) -> Dict[str, str]:
    try:
        return heap_freshness.root_entries((Path(directory) / "ROOT").read_text(encoding="utf-8"))
    except OSError:
        return {}


def _top(files: Files) -> Files:
    """The files no other one of them imports: naming these is enough, the rest comes with them."""
    imported = {i for f in files for i in f["imports"]}
    return [f for f in files if f["file"] not in imported]


def _build(files: Files, listed: Dict[str, Any], path: str, session: Any, heap_pool: Any,
           group: str) -> Tuple[str, str, Dict[str, str]]:
    """How to build a heap with `files`: (what to do, its name, file -> theory name in it)."""
    own, library = _own(files, getattr(session, "session_dirs", None) or [])
    paths = {os.path.realpath(f["file"]) for f in own}

    def named(heap: str) -> Dict[str, str]:
        return {**{f["file"]: f["theory"] for f in library},
                **{f["file"]: f"{heap}.{_base(f['theory'])}" for f in own}}

    for entry in heap_pool.list(group):  # a heap of just these files: older versions of them
        if own and paths == {os.path.realpath(t["path"]) for t in entry.get("theory_files") or []}:
            return f"call {call('isabelle_build_heap', entry)}", entry["session_name"], named(entry["session_name"])

    members, places = {f["file"] for f in files}, {os.path.dirname(f["file"]) for f in own}
    sessions = {f["theory"].rpartition(".")[0] for f in own} - {"", "Draft"}
    # a session of the project that has them, but neither this file nor one that changes
    changing = [f["theory"] for f in listed["files"] if f["file"] not in members]
    if len(sessions) == 1 and os.path.dirname(path) not in places:
        name = next(iter(sessions))
        for d in getattr(session, "session_dirs", None) or []:
            if (name in _root_sessions(d) and all(f["theory"].startswith(name + ".") for f in own)
                    and not any(t.startswith(name + ".") for t in changing)):
                build = call("isabelle_build_heap", {"task_group": group, "project": d, "session_name": name})
                return f"call {build}", name, named(name)

    theories = " ".join(f'"{_base(f["theory"])}"' for f in _top(files) if f in own) + "".join(
        f' "{f["theory"]}"' for f in _top(files) if f in library)
    base = next((e for e in heap_pool.list(group) if e["session_name"] == session.field), None)
    extend = base is not None and base["root_dir"] == base["project"]
    if extend:  # Isabelle refuses a directory that is named twice
        places -= {base["project"], *(os.path.dirname(t["path"]) for t in base.get("theory_files") or [])}
    needed = sorted({f["theory"].partition(".")[0] for f in library})
    clauses = ((f"  sessions {' '.join(chr(34) + s + chr(34) for s in needed)}\n" if needed else "")
               + (f"  directories {' '.join(chr(34) + d + chr(34) for d in sorted(places))}\n" if places else "")
               + f"  theories {theories.strip()}\n")
    plain = " (these files must import each other by plain name)" if sessions else ""
    if extend:
        # the file runs on the agent's own heap: one heap with both, not a second one
        build = call("isabelle_build_heap", base)
        return (f"add to the entry of session {base['session_name']} in {base['project']}/ROOT{plain}\n{clauses}"
                f"then call {build}"), base["session_name"], named(base["session_name"])
    digest = hashlib.sha1("\n".join(sorted(f["file"] for f in files)).encode()).hexdigest()[:6]
    name = f"Unchanged_{digest}"  # the same files give the same name: the call joins its own build
    directory = f"{os.path.dirname(path)}/{name}"
    roots = f" and {directory}/ROOTS with the line\n{base['root_dir']}\n" if base is not None else ""
    build = call("isabelle_build_heap", {"task_group": group, "project": directory, "session_name": name})
    return (f"write {directory}/ROOT{plain} with\nsession {name} = \"{session.field}\" +\n{clauses}{roots}"
            f"then call {build}"), name, named(name)


def text(found: Any, listed: Dict[str, Any], path: str, session: Any, heap_pool: Any) -> str:
    """The hint for the check of `path`. `found`: source_checks.Repeated."""
    files, group = found.files, session.task_group or "default"
    facts = ("Checked from source again although nothing in them changed: "
             + _listed([f"{f['file']} ({_nth(f['checks'])})" for f in files])
             + f". This took {found.seconds:.0f} s this time. ")
    if heap_pool is None:
        return facts.strip()
    usable = _usable_heap(files, heap_pool, group)
    if usable is not None:
        entry, names = usable
        heap, imports = entry["session_name"], _imports_to_change(usable[1], listed, path)
        facts += f"The heap {heap} of task group {group} contains them with the same content. "
        if heap == session.field:
            return facts + f"This file is open on it; to use its theories, {imports}."
        return facts + f"Call {_open_call(path, group, heap)}{_then(imports)}."
    steps, heap, names = _build(files, listed, path, session, heap_pool, group)
    return (facts + f"No heap of task group {group} contains them as they are now. To build one, {steps}. "
            f"When it is built, call {_open_call(path, group, heap)}"
            + _then(_imports_to_change(names, listed, path)) + ".")
