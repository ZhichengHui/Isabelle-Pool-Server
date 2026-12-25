"""The theory sources of a project and of a heap built from it, with their content hashes."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Dict, List, Optional

from server.app.core.logging import get_logger

logger = get_logger(__name__)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def theory_files(project: Path) -> List[Path]:
    """Top-level .thy files of the project (v1: non-recursive)."""
    return sorted(project.glob("*.thy"), key=lambda p: p.name)


def heap_theories(name: str) -> Optional[List[Dict[str, str]]]:
    """The theories that the built heap `name` itself contains (not those of the heaps below it),
    from its build database: [{"theory": "H.T", "path": file, "sha1": digest of the built text}].
    The files may lie anywhere, also outside the project directory. None when the heap or its
    database cannot be read. The directory is never consulted: a draft in it is not in the heap."""
    from server.app.services import image_select  # it imports heap_pool, which imports this module

    try:
        image = image_select.images().get(name)
        db = image_select.db_sources(image) if image is not None else None
        if db is None:
            return None
        built = {t.rpartition(".")[2]: t for t in image_select.own_theories(image)}
        env = image_select.settings()
    except Exception:  # pylint: disable=broad-exception-caught
        logger.exception("cannot read the theories of heap %s", name)
        return None
    found: List[Dict[str, str]] = []
    for sha1, source in db[0]:
        stem = source.rpartition("/")[2]
        theory = built.get(stem[:-4]) if stem.endswith(".thy") else None
        path = image_select.resolve_source(source, env) if theory else None
        if theory and path is not None:
            found.append({"theory": theory, "path": str(path), "sha1": sha1})
    return found


def session_files(name: str, project: Path, files: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The manifest entries of the theories that the built heap `name` contains (heap_theories),
    each with its `theory` name and the `sha1` of the built text. Only when the build database
    cannot be read are they `files`, without `theory`: then no session imports them unasked."""
    built = [t for t in heap_theories(name) or [] if Path(t["path"]).is_file()]
    if not built:
        logger.warning("heap %s of %s: no theories in its build database", name, project)
        return files
    return [{**h, "theory": t["theory"], "sha1": t["sha1"]}
            for t, h in zip(built, hashes([Path(t["path"]) for t in built]))]


def scan_sources(project: Path) -> List[Dict[str, Any]]:
    return hashes(theory_files(project))


def hashes(paths: List[Path]) -> List[Dict[str, Any]]:
    return [
        {
            "path": str(p),
            "sha256": sha256_file(p),
            "mtime": p.stat().st_mtime,
        }
        for p in paths
    ]
