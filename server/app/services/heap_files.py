"""The files of the heap images on disk, their size and the volume they are on, and which images are
built on which."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from . import heap_freshness

MB = 1024 * 1024


def _select() -> Any:
    from server.app.services import image_select  # it imports heap_pool, which imports this module

    return image_select


def images() -> Dict[str, Path]:
    return _select().images()


def heap_files(name: str) -> List[Path]:
    """The files of session `name` in the user's heap directory: image, build database, logs."""
    env = _select().settings()
    base, ml = env.get("ISABELLE_HEAPS", ""), env.get("ML_SYSTEM", "")
    dirs = Path(base).glob(f"{ml}_*") if base and ml else []
    names = [name] + [f"log/{name}{end}" for end in ("", ".db", ".gz", ".db-journal", ".db-wal", ".db-shm")]
    return [d / n for d in dirs for n in names if (d / n).is_file()]


def size_mb(name: str) -> float:
    return round(sum(f.stat().st_size for f in heap_files(name)) / MB, 1)


def disk() -> Optional[Dict[str, Any]]:
    """The volume that the heaps are on."""
    try:
        path = Path(_select().settings()["ISABELLE_HEAPS"])
        while not path.exists():
            path = path.parent
        usage = shutil.disk_usage(path)
    except (OSError, KeyError, subprocess.SubprocessError):
        return None
    return {"free_mb": round(usage.free / MB, 1), "total_mb": round(usage.total / MB, 1)}


def images_below(name: str, imgs: Dict[str, Path]) -> Set[str]:
    """The images that image `name` is built on."""
    found: Set[str] = set()
    todo = [name]
    while todo:
        db = _select().db_sources(imgs[todo.pop()])
        new = {i for i in (db[1] if db else []) if i in imgs} - found
        found |= new
        todo.extend(new)
    return found - {name}


def remove(files: List[Path]) -> float:
    freed = 0
    for f in files:
        freed += f.stat().st_size
        f.unlink()
    return round(freed / MB, 1)


def parents(root_text: str, name: str) -> List[str]:
    """The sessions of the same ROOT that `name` is built on: a build of it builds them too."""
    entries, found = heap_freshness.root_entries(root_text), []
    while name in entries:
        words = entries[name].split()
        name = words[words.index("=") + 1].strip('"') if "=" in words[:-1] else ""
        if name in found:
            break
        if name in entries:
            found.append(name)
    return found
