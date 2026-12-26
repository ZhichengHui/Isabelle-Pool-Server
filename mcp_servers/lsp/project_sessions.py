"""Session-qualified imports of a file's own project (`imports "Sat_Spec.Sat_Spec"`).

Such an import names a session defined by a ROOT file of the project the file belongs to. The
server can resolve it only when it knows the project's session directories (`isabelle build -d`),
and a session can only start on an image that exists (the server never builds one during session
start). So, for a file inside a git repository whose ROOT files define the sessions its imports
name, the binding and scratch sessions are acquired with

  - session_dirs: the directories of the repository whose ROOT files define these sessions, and
  - field: the first ancestor of the imported session that the project does not define (the
    image the project builds on, e.g. AutoCorrode); the project's own theories load from source.

Files whose imports name no session of their project keep the previous behaviour (no dirs, the
field from the server's suggestion), and so do sessions that Isabelle already knows: those of the
directories registered in the Isabelle user dir's ROOTS files (e.g. a library whose sources are
registered for its heap), which the server resolves, and starts on, by itself.
"""
from __future__ import annotations

import glob
import os
import re
from typing import Dict, List, Optional, Tuple

# Directories never searched for ROOT files: VCS data, build output, and the scratch copies and
# worktrees that tools create inside a repository.
_SKIP_DIRS = {"target", "dev", "worktrees", "node_modules", "__pycache__", "sessions"}
_MAX_DIRS = 64

# `session "Name" (groups) in "dir" = "Parent" +` (quotes optional); `chapter` lines are ignored.
_SESSION_RE = re.compile(
    r'\bsession\s+"?([A-Za-z0-9_+\-.]+)"?\s*(?:\([^)]*\)\s*)?(?:in\s+"?[^"=\s]+"?\s*)?=\s*"?([A-Za-z0-9_+\-.]+)"?')
_QUALIFIED_RE = re.compile(r'^"?([A-Za-z0-9_+\-]+)\.[A-Za-z0-9_\'.]+"?$')


def find_project_root(path: str) -> Optional[str]:
    """The nearest ancestor directory of `path` that is the root of a git repository (holds a
    `.git` directory or file); without a repository the outermost ancestor directory that holds a
    ROOT file, or None."""
    d = os.path.dirname(os.path.abspath(path))
    outermost = None
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            return d
        if os.path.isfile(os.path.join(d, "ROOT")):
            outermost = d
        parent = os.path.dirname(d)
        if parent == d:
            return outermost
        d = parent


def project_session_dirs(root: str) -> List[str]:
    """The directories under `root` that hold a ROOT file, sorted (at most _MAX_DIRS)."""
    found: List[str] = []
    for d, subdirs, files in os.walk(root):
        subdirs[:] = sorted(s for s in subdirs if not s.startswith(".") and s not in _SKIP_DIRS)
        if "ROOT" in files:
            found.append(d)
            if len(found) >= _MAX_DIRS:
                break
    return sorted(found)


def without_duplicates(dirs: List[str]) -> List[str]:
    """`dirs` without those whose ROOT defines a session that an earlier one defines already
    (Isabelle refuses a session defined twice; the outer directory comes first)."""
    names: set = set()
    kept: List[str] = []
    for d in sorted(dirs, key=lambda d: (d.count(os.sep), d)):
        own = set(session_parents([d]))
        if not own & names:
            names |= own
            kept.append(d)
    return kept


def session_parents(dirs: List[str]) -> Dict[str, str]:
    """Session name -> parent session, from the ROOT files of `dirs`."""
    parents: Dict[str, str] = {}
    for d in dirs:
        try:
            with open(os.path.join(d, "ROOT"), encoding="utf-8") as f:
                text = f.read()
        except OSError:
            continue
        for name, parent in _SESSION_RE.findall(text):
            parents.setdefault(name, parent)
    return parents


def _roots_sessions(d: str, seen: set) -> List[str]:
    """Session names of directory `d` (its ROOT) and of the directories its ROOTS file lists."""
    d = os.path.realpath(d)
    if d in seen:
        return []
    seen.add(d)
    names = list(session_parents([d]))
    try:
        with open(os.path.join(d, "ROOTS"), encoding="utf-8") as f:
            subdirs = [ln.strip() for ln in f if ln.strip() and not ln.lstrip().startswith("#")]
    except OSError:
        subdirs = []
    for s in subdirs:
        names += _roots_sessions(os.path.join(d, s), seen)
    return names


def registered_sessions() -> set:
    """Sessions Isabelle already knows from the user dir: those of the directories listed in
    ~/.isabelle/*/ROOTS (and the ROOTS files below them)."""
    names: set = set()
    seen: set = set()
    for roots in glob.glob(os.path.expanduser("~/.isabelle/*/ROOTS")):
        try:
            with open(roots, encoding="utf-8") as f:
                dirs = [ln.strip() for ln in f if ln.strip() and not ln.lstrip().startswith("#")]
        except OSError:
            continue
        for d in dirs:
            names.update(_roots_sessions(os.path.expanduser(d), seen))
    return names


def outside_ancestor(session: str, parents: Dict[str, str]) -> Optional[str]:
    """The first ancestor of `session` (itself excluded) that `parents` does not define, or None
    (a cycle, or a session the project does not define)."""
    if session not in parents:
        return None
    seen = set()
    s = session
    while s in parents:
        if s in seen:
            return None
        seen.add(s)
        s = parents[s]
    return s


def _needed(dirs: List[str], sessions: List[str]) -> List[str]:
    """Those of `dirs` whose ROOT defines one of `sessions` or a session that such an entry names (its
    parent, `sessions`). The others are left out: Isabelle refuses all of them when two sessions,
    also unused ones, name the same directory."""
    texts: Dict[str, str] = {}
    for d in dirs:
        try:
            with open(os.path.join(d, "ROOT"), encoding="utf-8") as f:
                texts[d] = f.read()
        except OSError:
            continue
    home = {name: d for d in texts for name in session_parents([d])}
    kept: set = set()
    todo = [s for s in sessions if s in home]
    while todo:
        d = home[todo.pop()]
        if d not in kept:
            kept.add(d)
            words = set(re.findall(r"[A-Za-z0-9_+\-]+", texts[d]))
            todo.extend(s for s in home if s in words)
    return [d for d in dirs if d in kept]


def project_context(imports: List[str], file_path: str) -> Tuple[Optional[str], Tuple[str, ...]]:
    """(field, session_dirs) for a file whose imports name sessions of its own project, else
    (None, ()). The field is the image the first such import's session builds on."""
    root = find_project_root(file_path)
    if root is None:
        return None, ()
    known = registered_sessions()
    project_sessions: List[str] = []
    for name in imports:
        m = _QUALIFIED_RE.match(name)
        if m and m.group(1) not in known:
            project_sessions.append(m.group(1))
    if not project_sessions:
        return None, ()
    dirs = _needed(without_duplicates(project_session_dirs(root)), project_sessions)
    parents = session_parents(dirs)
    for s in project_sessions:
        field = outside_ancestor(s, parents)
        if field is not None:
            return field, tuple(dirs)
    return None, ()
