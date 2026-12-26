"""Opening a file never blocks a tool call for longer than Config.OPEN_WAIT plus one check.

Opening has many waits of different lengths (the choice of the image, a place in the pool, memory,
the start of a prover, a lock another call holds, the first check). They run in a task of their own;
the tool call waits for it at most OPEN_WAIT seconds and then answers what the file is waiting for
(`still_opening`), while the task goes on. The next call on the file waits for the same task, and
gets its error if it failed in between. Once that task is done, the call checks the file as it is
now, and has the time of one check for it even when the wait used up OPEN_WAIT."""
from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable, Dict, Tuple

from . import check_state
from .config import Config

SELECT = "choosing the heap image for the file's imports (a check that the image is up to date)"
START = ("starting an Isabelle session (waiting for the server: a prover that starts and loads its "
         "heap image, or another session of the group that starts first)")
LOCK = "waiting for another call on this file to finish its check"
HEAP = "asking the server whether the session's heap changed"
CHECK = (f"checking the file (the check itself reports after {Config.LOAD_TIMEOUT:.0f} s; before it, "
         "the session finishes the request it is working on, e.g. sledgehammer or a query)")


class StillOpening(Exception):
    """The file is not open yet; `info` is the tool's answer."""

    def __init__(self, info: Dict[str, Any]) -> None:
        super().__init__(info["detail"])
        self.info = info


def one_check() -> float:
    """Seconds that a check of an open file may take until it reports."""
    return Config.LOAD_TIMEOUT + 15.0


def limit() -> float:
    """Never shorter than one check of the file, or no call would ever see a report."""
    return max(Config.OPEN_WAIT, one_check())


def stage(pool: Any, canon: str, text: str) -> None:
    """Note what the open of `canon` waits for now."""
    pool._open_stage[canon] = (text, time.monotonic())


def _answer(pool: Any, canon: str, started: float) -> StillOpening:
    now = time.monotonic()
    what, since = pool._open_stage.get(canon, (START, started))
    note = pool._open_notes.get(canon)
    return StillOpening({
        "state": check_state.CHECKING,
        "error": "still_opening",
        "file": canon,
        "waiting_for": what,
        "waiting_for_s": round(now - since),
        "opening_for_s": round(now - started),
        "detail": (
            f"The file is not ready after {now - started:.0f} s, so there is no result for it yet "
            "(neither correct nor wrong). It is still being opened in the background: call the tool "
            "again to continue waiting for it; do not close it, that would start it over."),
        **({"heap_note": note} if note else {}),
    })


async def bounded(pool: Any, canon: str, work: Callable[[], Awaitable[Any]]) -> Any:
    """Run `work` (open and check `canon`) and return its result, or raise StillOpening."""
    deadline = time.monotonic() + limit()
    latest = deadline + one_check()
    while canon in pool._opening:  # an earlier call's open that nobody has seen the end of
        task, started = pool._opening[canon]
        await _wait(pool, canon, task, started, deadline)
        if pool._opening.get(canon, (None,))[0] is task:
            del pool._opening[canon]
        if not task.cancelled() and task.exception() is not None:
            raise task.exception()
        deadline = min(latest, max(deadline, time.monotonic() + one_check()))
    started = time.monotonic()
    pool._open_stage.pop(canon, None)
    pool._open_notes.pop(canon, None)
    task = asyncio.create_task(work())  # type: ignore[arg-type]
    await _wait(pool, canon, task, started, deadline)
    return task.result()


async def _wait(pool: Any, canon: str, task: asyncio.Task, started: float, deadline: float) -> None:
    try:
        await asyncio.wait({task}, timeout=max(0.0, deadline - time.monotonic()))
    except asyncio.CancelledError:  # the client gave up; the open goes on for its next call
        _keep(pool, canon, task, started)
        raise
    if not task.done():
        _keep(pool, canon, task, started)
        raise _answer(pool, canon, started)


def _keep(pool: Any, canon: str, task: asyncio.Task, started: float) -> None:
    if task.done():
        return
    entry: Tuple[asyncio.Task, float] = (task, started)
    pool._opening.setdefault(canon, entry)
    # retrieved here, so that an error nobody asks for again leaves no asyncio warning
    task.add_done_callback(lambda t: t.cancelled() or t.exception())
