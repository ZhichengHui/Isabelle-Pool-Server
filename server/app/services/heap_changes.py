"""Changes of a session's heap sources since its prover started.

A prover keeps the theories of its heap (the session image and the images below it) as they were
when it started: an edit of their files has no effect on it, and Isabelle does not say so. The
sources and their SHA1 digests are recorded here from the build databases when a prover starts,
and compared with the files on disk on request. Sources of the distribution (``~~/``) and files
that differ from the build already at the start are left out."""
from __future__ import annotations

import hashlib
import sqlite3
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from server.app.core.logging import get_logger
from server.app.services import image_select

logger = get_logger(__name__)

Built = Dict[str, Tuple[str, str]]  # file -> (session, SHA1 at the build)
_digests: Dict[str, Tuple[Any, Optional[str]]] = {}  # file -> (stat, SHA1)
_started: "OrderedDict[str, Baseline]" = OrderedDict()  # backend tag -> baseline, until its session takes it
_STARTED_MAX = 100


@dataclass
class Baseline:
    field: str
    files: Built


def _digest(path: str) -> Optional[str]:
    """SHA1 of the file, None when it cannot be read; read again only when its stat changed."""
    stat = image_select.file_stat(Path(path))
    hit = _digests.get(path)
    if hit is None or hit[0] != stat:
        try:
            value = hashlib.sha1(Path(path).read_bytes()).hexdigest() if stat else None
        except OSError:
            value = None
        hit = _digests[path] = (stat, value)
    return hit[1]


file_digest = _digest  # for heap_freshness.py


def built_sources(field: str) -> Built:
    """The sources of image `field` and of the images below it, as their build databases say."""
    imgs, env, found = image_select.images(), image_select.settings(), {}
    todo, seen = [field], set()
    while todo:
        name = todo.pop()
        if name in seen or name not in imgs:
            continue
        seen.add(name)
        db = image_select.db_sources(imgs[name])
        if db is None:
            continue
        sources, inputs = db
        for digest, source in sources:
            path = None if source.startswith(("<", "~~/")) else image_select.resolve_source(source, env)
            if path is not None:
                found.setdefault(str(path), (name, digest))
        todo.extend(inputs)
    return found


def record_start(tag: str, field: str) -> None:
    """Remember the heap sources of the prover that backend `tag` starts on. Never fails."""
    try:
        files = {f: v for f, v in built_sources(field).items() if _digest(f) == v[1]}
    except (OSError, ValueError, sqlite3.Error, image_select.subprocess.SubprocessError) as e:
        logger.warning("heap sources of %s not recorded: %s: %s", field, type(e).__name__, e)
        return
    _started[tag] = Baseline(field, files)
    while len(_started) > _STARTED_MAX:
        _started.popitem(last=False)


def take_start(tag: str) -> Optional[Baseline]:
    return _started.pop(tag, None)


def changes(baseline: Optional[Baseline]) -> Dict[str, Any]:
    """`changed`: the heap's files that differ from what the prover holds, each with its session.
    `rebuilt`: the heap on disk has their present text, so a new prover would use it."""
    if baseline is None:
        return {"changed": [], "rebuilt": False}
    changed = [f for f, (_, digest) in baseline.files.items() if _digest(f) != digest]
    rebuilt = False
    if changed:
        try:
            now = built_sources(baseline.field)
            rebuilt = bool(now) and all(_digest(f) == digest for f, (_, digest) in now.items()
                                        if f in baseline.files or f in changed)
        except (OSError, ValueError, sqlite3.Error):
            pass
    return {"changed": [{"file": f, "session": baseline.files[f][0]} for f in sorted(changed)],
            "rebuilt": rebuilt}
