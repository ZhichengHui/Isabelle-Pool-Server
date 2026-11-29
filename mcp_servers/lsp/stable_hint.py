"""A note when a new session checks imported theories from source that have not changed.

The server builds no heap on its own (heap_notes.py): every theory a file imports that the heap it
is opened on does not contain is checked from source when the file's session starts. Which theories
belong in a heap only the agent can tell, because it depends on what it is going to change. What
the MCP can see is the evidence: a theory that a new session checks from source with the same
content as the last time a session checked it from source did not need to be checked again. When
that happens the first result after the open says so (`heap_note`), names those theories, and
points at the skill's "Heaps" section; the decision stays with the agent.

The theories checked from source are approximated by the watched import files (import_watch.py:
the project theory files the file imports, directly or indirectly) without the ROOT files and
without the theories of the session the file is opened on (`heap_session`), which come from its
heap. Only a session the server newly created counts: a reused one (`reused` in the acquire answer)
checked nothing.
"""
from __future__ import annotations

import hashlib
import os
from typing import Dict, List, Optional, Sequence

from .heap_notes import session_dirs_of

MAX_NAMED = 12


def _digest(path: str) -> Optional[str]:
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def checked_from_source(watched: Sequence[str], heap_session: Optional[str],
                        session_dirs: Sequence[str]) -> List[str]:
    """The theory files among `watched` that a new session checks from source."""
    heap_dir = session_dirs_of(session_dirs).get(heap_session) if heap_session else None
    prefix = os.path.join(os.path.abspath(heap_dir), "") if heap_dir else None
    return [p for p in watched
            if p.endswith(".thy") and not (prefix and os.path.abspath(p).startswith(prefix))]


def unchanged_note(paths: Sequence[str], seen: Dict[str, str]) -> Optional[str]:
    """Record the content of `paths` (checked from source by a new session) in `seen` (path ->
    content digest at the last such check) and return the note naming those whose content is the
    same as at the last check; None when there are none."""
    same: List[str] = []
    for p in paths:
        d = _digest(p)
        if d is None:
            continue
        if seen.get(p) == d:
            same.append(p)
        seen[p] = d
    if not same:
        return None
    shown = ", ".join(same[:MAX_NAMED]) + (f" and {len(same) - MAX_NAMED} more"
                                          if len(same) > MAX_NAMED else "")
    return (f"This file's new session checked {len(same)} imported "
            f"{'theory' if len(same) == 1 else 'theories'} from source again although "
            f"{'it has' if len(same) == 1 else 'they have'} not changed since a session last "
            f"checked {'it' if len(same) == 1 else 'them'}: {shown}. If you are not going to change "
            f"{'it' if len(same) == 1 else 'them'} soon, put {'it' if len(same) == 1 else 'them'} "
            "into a heap and open this file on it (skill isabelle-proof-development, section "
            "\"Heaps\"); then no session checks them again.")
