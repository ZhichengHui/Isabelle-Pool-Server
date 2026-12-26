"""MULTI_FILE: an open file and the files it imports are one document that the server reads from
disk; the header is part of it."""
from __future__ import annotations

import re
from typing import List

from . import heap_state, import_watch
from .header_context import file_context


def header_of(text: str) -> str:
    """The text up to the header's `begin` (a longer piece when a comment contains the word)."""
    return re.split(r"\bbegin\b", text, maxsplit=1)[0]


async def text_changed(pool, binding, text: str) -> bool:
    """Whether the file's own text is new since the last check (a changed header is followed). The
    file is checked again either way: the server compares the imported files too."""
    changed = text != binding.cached_text
    if changed and binding.cached_text is not None:
        await follow_header(pool, binding, text)
    return changed


async def follow_imports(pool, binding, text: str) -> None:
    """Without MULTI_FILE: a session has the imports it was started with, so a changed header or a
    changed imported file needs a new one."""
    if binding.cached_text is not None and header_of(text) != header_of(binding.cached_text):
        await heap_state.new_session(pool, binding)
    elif binding.import_files:
        now = import_watch.state(binding.import_files)
        if now != binding.import_state:
            await import_watch.refresh(pool, binding, now)


async def follow_header(pool, binding, text: str) -> None:
    """MULTI_FILE: a changed header is part of the synced text, except when its imports need
    another image or other session directories than the session has: then a new session."""
    if header_of(text) == header_of(binding.cached_text or ""):
        return
    notes: List[str] = []
    _, field_, dirs = await file_context(await pool.client(), text, binding.file_path,
                                         binding.heap_session, binding.task_group, notes)
    if notes:  # the new imports are loaded from source: shown with the next result
        binding.heap_note, binding.heap_note_shown = notes[0], False
    if binding.heap_session or (field_, tuple(dirs)) == binding.context:
        return
    await heap_state.new_session(pool, binding)
