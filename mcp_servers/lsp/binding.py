"""What the MCP keeps per open file (moved out of pool.py, which re-exports these names)."""
from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


def canonical_path(file_path: str) -> str:
    return os.path.realpath(os.path.expanduser(file_path))


def attempt_prefix(text: str, line: int) -> str:
    """The file's text BEFORE 1-based `line` (multi_attempt prefix truncation)."""
    lines = text.splitlines()
    return "\n".join(lines[: line - 1]) + "\n"


@dataclass
class FileBinding:
    file_path: str  # canonical
    session_id: str
    lease_id: str
    task_group: str
    heap_session: Optional[str] = None
    cached_text: Optional[str] = None
    last_report: Optional[Dict[str, Any]] = None
    # check_state.running_keys of each command the last report shows `running` -> the
    # monotonic time of the load in which this MCP first saw it running (a
    # lower bound of when it started: PIDE keeps an unchanged command running
    # across incremental syncs).
    running_since: Dict[Tuple[Any, ...], float] = field(default_factory=dict)
    # the server's step time limit (s) from its last load_document answer; None = no limit.
    # With a limit, the server stops a command that runs longer and reports it failed.
    step_time_limit_s: Optional[float] = None
    # shown once in the next result (server.py): e.g. that the file was reopened because an
    # imported theory changed (import_watch.refresh)
    heap_note: Optional[str] = None
    heap_note_shown: bool = False
    # import_watch.py: the project files this file imports, their state when the session started,
    # and its digest (the scratch sessions of the file are keyed by it)
    import_files: List[str] = field(default_factory=list)
    import_state: Tuple[Any, ...] = ()
    import_digest: str = ""
    heap_outdated: Optional[Dict[str, Any]] = None  # heap_state.py
    context: Tuple[Any, ...] = ()  # multi_file.py: the session's image and directories
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
