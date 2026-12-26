"""Files checked from source again although nothing changed, counted over all sessions of the server.

After a check of a file the backend lists the files it imports from source when the prover checked
one of them since the last list (source_checks.scala). A check is known by the prover and the
execution, so a file that several sessions of one prover show counts once, and a new session, a new
prover or a file closed and opened again counts again. `digest` covers the file and all it imports
from source: a file that was checked again because an import changed has changed too. A session on
another heap is counted for itself, because its heap may hold another version of what the file uses.

From MIN_CHECKS checks and MIN_SECONDS on, the answer of that check carries `heap_hint`: the files,
how often, how long, and the call that ends it (heap_hint.py). One check gives at most one hint."""
from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence

from server.app.core.logging import get_logger

logger = get_logger(__name__)

# The hint appears when files were checked with the same content for at least the MIN_CHECKS-th time
# and this took at least MIN_SECONDS in all this time.
MIN_CHECKS = 3
MIN_SECONDS = 60.0

_CALL_TIMEOUT_S = 20.0


@dataclass
class _Seen:
    digest: str
    checks: Dict[str, int] = field(default_factory=dict)  # by the sources of the session's heap


@dataclass
class Repeated:
    """The files of one check that were checked before with the same content."""
    files: List[Dict[str, Any]]  # as the backend lists them, with `checks`
    seconds: float


class SourceChecks:
    def __init__(self) -> None:
        self._seen: Dict[str, _Seen] = {}
        self._lock = threading.Lock()

    def record(self, files: Sequence[Dict[str, Any]], heap: str = "") -> Optional[Repeated]:
        """Count the new checks among `files` (imported ones first); what repeats an earlier check,
        if it is enough for a hint. Files with errors or a `sorry`, and files that import such a
        file, are counted but not returned: no heap can be built from them."""
        repeated, usable = [], set()
        with self._lock:
            for f in files:
                if f["clean"] and usable.issuperset(f["imports"]):
                    usable.add(f["file"])
                if not f["new"]:
                    continue
                seen = self._seen.get(f["file"])
                if seen is None or seen.digest != f["digest"]:
                    seen = self._seen[f["file"]] = _Seen(f["digest"])
                checks = seen.checks[heap] = seen.checks.get(heap, 0) + 1
                if checks >= MIN_CHECKS and f["file"] in usable:
                    repeated.append({**f, "checks": checks})
        seconds = _length(t for f in repeated for t in f["busy"])
        return Repeated(repeated, seconds) if repeated and seconds >= MIN_SECONDS else None


def _length(times: Iterable[Sequence[int]]) -> float:
    """The seconds covered by the time spans (ms), parallel ones once."""
    total, end = 0, 0
    for start, stop in sorted(times):
        total += max(0, stop - max(start, end))
        end = max(end, stop)
    return total / 1000.0


_checks = SourceChecks()


def _heap_sources(session: Any) -> str:
    """A short name of the sources of the session's heap (none for the distribution's heaps)."""
    built = getattr(getattr(session, "heap_baseline", None), "files", None) or {}
    return hashlib.sha1(repr(sorted((f, v[1]) for f, v in built.items())).encode()).hexdigest() if built else ""


def after_check(session: Any, heap_pool: Any, path: Optional[str]) -> Optional[str]:
    """The hint after a check of the file `path` in `session`, else None. Never fails."""
    from server.app.services import heap_hint  # it imports heap_pool

    try:
        raw = session._call_backend(  # pylint: disable=protected-access
            lambda: session.backend.raw.source_checks(), timeout=_CALL_TIMEOUT_S)
        if not isinstance(raw, str) or not raw:
            return None
        listed = json.loads(raw)
        found = _checks.record(listed["files"], _heap_sources(session))
        if found is None or path is None:
            return None
        return heap_hint.text(found, listed, path, session, heap_pool)
    except Exception:  # pylint: disable=broad-exception-caught  # a hint: the check itself stands
        logger.exception("the files checked from source again could not be determined")
        return None
