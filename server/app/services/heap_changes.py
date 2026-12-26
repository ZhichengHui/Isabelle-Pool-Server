"""Changes of a session's heap sources since its prover started.

A prover keeps the theories of its heap (the session image and the images below it) as they were
when it started: an edit of their files has no effect on it, and Isabelle does not say so. The
sources and their SHA1 digests are recorded here from the build databases when a prover starts,
and compared with the files on disk on request: also those that differed already at the start (a
prover that is still running serves new sessions on a heap that is out of date). The ROOT files of
the session directories are watched as well: a prover reads them once. Only the sources of the
distribution (``~~/``) are left out."""
from __future__ import annotations

import hashlib
import os
import sqlite3
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from server.app.core.logging import get_logger
from server.app.services import image_select

logger = get_logger(__name__)

Built = Dict[str, Tuple[str, str]]  # file -> (session, SHA1 at the build)
_digests: Dict[str, Tuple[Any, Optional[str]]] = {}  # file -> (stat, SHA1)
_started: "OrderedDict[str, Baseline]" = OrderedDict()  # backend tag -> baseline, until its session takes it
_STARTED_MAX = 100
ROOTS = "ROOT"  # the `session` of a changed ROOT file


@dataclass
class Baseline:
    field: str
    files: Built
    roots: Dict[str, Optional[str]] = field(default_factory=dict)  # ROOT file -> digest of its entries
    unknown: str = ""  # why the files of the heap could not be determined


def _state(path: str) -> Optional[Tuple[int, ...]]:
    """Changes with every write, also one that keeps size and mtime."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino


def _digest(path: str) -> Optional[str]:
    """SHA1 of the file, None when it cannot be read; read again only when its stat changed."""
    stat = _state(path)
    hit = _digests.get(path)
    if hit is None or hit[0] != stat:
        try:
            value = hashlib.sha1(Path(path).read_bytes()).hexdigest() if stat else None
        except OSError:
            value = None
        hit = _digests[path] = (stat, value)
    return hit[1]


file_digest = _digest  # for heap_freshness.py


def _sources(field: str) -> Tuple[Built, List[str]]:
    """The sources of image `field` and of the images below it, as their build databases say, and
    what could not be determined."""
    imgs, env, found = image_select.images(), image_select.settings(), {}
    todo, seen, missing = [field], set(), []
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        db = image_select.db_sources(imgs[name]) if name in imgs else None
        if db is None:
            missing.append(f"the build database of {name} is missing")
            continue
        sources, inputs = db
        for digest, source in sources:
            if source.startswith(("<", "~~/")):
                continue
            path = image_select.resolve_source(source, env)
            if path is None:
                missing.append(f"{source} of {name} cannot be located")
            else:
                found.setdefault(str(path), (name, digest))
        todo.extend(i for i in inputs if not i.startswith("<"))  # <meta_info> etc.: no image
    return found, missing


def built_sources(field: str) -> Built:
    return _sources(field)[0]


def _roots(dirs: Sequence[str]) -> Dict[str, Optional[str]]:
    """The ROOT files of the session directories: the digest of what they say, without comments."""
    from server.app.services.heap_freshness import root_entries  # it imports this module

    found: Dict[str, Optional[str]] = {}
    for d in dirs:
        for name in ("ROOT", "ROOTS"):
            path = Path(d) / name
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, ValueError):
                found[str(path)] = None
                continue
            said = repr(sorted(root_entries(text).items())) if name == "ROOT" else text
            found[str(path)] = hashlib.sha1(said.encode()).hexdigest()
    return found


def record_start(tag: str, field: str, dirs: Optional[Sequence[str]] = None) -> None:
    """Remember the heap sources of the prover that backend `tag` starts on. Never fails."""
    try:
        files, missing = _sources(field)
        baseline = Baseline(field, files, _roots(dirs or ()), "; ".join(missing[:3]))
    except (OSError, ValueError, sqlite3.Error, image_select.subprocess.SubprocessError) as e:
        logger.warning("heap sources of %s not recorded: %s: %s", field, type(e).__name__, e)
        baseline = Baseline(field, {}, unknown=f"{type(e).__name__}: {e}")
    _started[tag] = baseline
    while len(_started) > _STARTED_MAX:
        _started.popitem(last=False)


def take_start(tag: str) -> Optional[Baseline]:
    return _started.pop(tag, None)


def changes(baseline: Optional[Baseline]) -> Dict[str, Any]:
    """`changed`: the files that differ from what the prover holds, each with the heap it is in (ROOTS:
    a ROOT file). `rebuilt`: a new prover would have their present text. `unknown`: why the heap's
    files are not known, else ""."""
    if baseline is None:
        return {"changed": [], "rebuilt": False, "unknown": "its files were not recorded when the prover started"}
    changed = [f for f, (_, digest) in baseline.files.items() if _digest(f) != digest]
    now = _roots(sorted({str(Path(f).parent) for f in baseline.roots}))
    roots = [f for f, digest in baseline.roots.items() if now.get(f) != digest]
    rebuilt = bool(roots)
    if changed:
        try:
            built = built_sources(baseline.field)
            rebuilt = bool(built) and all(_digest(f) == digest for f, (_, digest) in built.items()
                                          if f in baseline.files or f in changed)
        except (OSError, ValueError, sqlite3.Error):
            rebuilt = False
    return {"changed": [{"file": f, "session": baseline.files[f][0]} for f in sorted(changed)]
            + [{"file": f, "session": ROOTS} for f in sorted(roots)],
            "rebuilt": rebuilt, "unknown": baseline.unknown}


def outdated(session: Any) -> bool:
    """Whether the prover of `session` holds an old version of its heap or of a ROOT file."""
    return bool(changes(getattr(session, "heap_baseline", None))["changed"])
