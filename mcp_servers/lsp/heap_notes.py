"""Helpers for the notes a file's result carries about the heap its session starts on.

The server does not build heaps on its own: a file's session starts on the heap it is opened on
(`heap_session`, else the default image), and every imported theory that heap does not contain is
checked from source when the session starts. Which theories go into a heap is the agent's choice
(isabelle_build_heap; skill isabelle-proof-development, "Heaps"). The automatic import heaps of
2026-11-23 (server/app/services/import_heap.py) were removed: they put theories the agent was still
changing into a heap and rebuilt it after every edit of them.
"""
from __future__ import annotations

from typing import Dict, Optional, Sequence

from .project_sessions import session_parents


def session_dirs_of(dirs: Sequence[str]) -> Dict[str, str]:
    """Session name -> the directory whose ROOT defines it, for the project directories `dirs`."""
    out: Dict[str, str] = {}
    for d in dirs:
        for name in session_parents([d]):
            out.setdefault(name, d)
    return out


def join_notes(*notes: Optional[str]) -> Optional[str]:
    """The notes that are there, one after the other; None when there are none."""
    present = [n for n in notes if n]
    return " ".join(present) if present else None
