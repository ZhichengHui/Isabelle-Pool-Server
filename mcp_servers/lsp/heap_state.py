"""The heap of a session and the files it was built from (server: services/heap_changes.py).

A session keeps the heap it started on. After an edit of a theory of that heap, results still come
from the old version: they say so (`heap_outdated`) until the heap is rebuilt; then the file
continues on a new session with the new heap."""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

import httpx

from .config import Config


async def _changes(pool, session_id: str, lease_id: str) -> Optional[Dict[str, Any]]:
    """The heap's changed files, None when there are none (or the server cannot tell)."""
    try:
        state = await (await pool.client()).heap_changes(session_id, lease_id=lease_id)
    except Exception:  # noqa: BLE001  (evicted session, older server: the next call handles it)
        return None
    return state if state.get("changed") else None


async def outdated(pool, binding) -> bool:
    return await _changes(pool, binding.session_id, binding.lease_id) is not None


async def new_session(pool, binding) -> None:
    """Continue `binding` on a new session, closing the old one."""
    fresh = await pool._create_binding(
        binding.file_path, binding.task_group, binding.heap_session, None, release_old=False)
    await pool._safe_destroy(binding)
    for name in ("session_id", "lease_id", "context"):
        setattr(binding, name, getattr(fresh, name))
    async with pool._bindings_lock:
        pool._bindings[binding.file_path] = binding


async def refresh(pool, binding) -> None:
    """Before a check: note the heap's changed files; move to the rebuilt heap when there is one."""
    state = await _changes(pool, binding.session_id, binding.lease_id)
    if state and state.get("rebuilt"):
        try:
            await new_session(pool, binding)
            binding.cached_text = state = None
        except httpx.HTTPStatusError:  # e.g. the build is just finishing: the next check retries
            pass
    binding.heap_outdated = state


async def fresh_scratch(pool, key: Tuple) -> Tuple[str, str]:
    """A scratch session whose heap is up to date: a warm one on an old heap is closed."""
    for _ in range(Config.SCRATCH_POOL_SIZE + 1):
        session_id, lease_id = await pool.acquire_scratch(key)
        if await _changes(pool, session_id, lease_id) is None:
            break
        await pool.drop_scratch(key, session_id, lease_id)
    else:
        session_id, lease_id = await pool.acquire_scratch(key)
    return session_id, lease_id


def attach(result: Dict[str, Any], state: Dict[str, Any]) -> None:
    changed = state["changed"]
    heaps = sorted({c["session"] for c in changed})
    result["heap_outdated"] = {
        "files": [c["file"] for c in changed],
        "note": f"These files belong to the heap this file runs on ({', '.join(heaps)}) and were changed "
                "after it was built. The changes are NOT in effect: this result uses the old versions. "
                "Rebuild the heap (isabelle_build_heap, or isabelle build -b); the next check then uses "
                "the new one.",
    }
