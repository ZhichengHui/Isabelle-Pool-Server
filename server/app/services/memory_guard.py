"""Soft memory limit per session (efficiency plan D2), and the step time limit.

Every ``Memory.GUARD_INTERVAL_S`` (5 s) the guard reads the ML heap of every open session
WITHOUT the session's worker queue and without a worker thread of the prover: the latest
runtime statistics Isabelle's own monitor posted (``ReplBackend.ml_heap``,
backend_memory.scala; refreshed every 0.5 s). The figure compared is the heap in use,
``size_heap - size_heap_free_last_GC`` (``size_heap`` alone is the heap the runtime has
reserved, which does not shrink when a big computation ends).

When it exceeds ``GUARD_HEAP_FRACTION`` (0.75) x the ML heap cap (``--maxheap``):
- a running ``attempt`` (isabelle_multi_attempt) is cancelled as a whole:
  ``cancel_attempts("memory")``; its unfinished candidates are reported
  ``cancelled == "memory"`` (the MCP shows ``cancelled_memory: true``);
- otherwise the file's running commands are cancelled (``Session.cancel_exec``,
  ``cancel_running_commands``); the next report of the session marks those commands
  and carries ``error_kind = "memory"`` (``annotate_report`` / ``memory_kind_since``).
After a cancel the session is skipped until its runtime reports another garbage
collection: until then the figures still show the memory of the cancelled work.

Step time limit (``Memory.STEP_TIME_LIMIT_S``, 0 = off): in the same loop the file's
running commands are listed by PIDE command id (``running_commands``); a command seen
running for the limit is cancelled alone (``cancel_commands``). The commands of the imported
files are listed too (with ``file``); their limit is ``Memory.IMPORT_STEP_TIME_LIMIT_S``, larger
because everything above an imported file fails with it. PIDE does not run a
cancelled command again while it and the text before it are unchanged, and the report
counts it failed, so every later report marks it with the reason (``annotate_report``,
by command id) until its command is edited.
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple

from server.app.core.config import Memory
from server.app.core.logging import get_logger
from server.app.services.internal_models import SessionStatus
from server.app.services.success_checker import ERROR_KIND_MEMORY

logger = get_logger(__name__)

MEMORY_CANCEL_TEXT = (
    "cancelled by the server's memory guard: the session's ML heap in use exceeded "
    "{pct}% of its limit ({limit_mb} MB) while this command ran; the command was "
    "stopped to keep the session alive (error_kind=memory). Change the command (a "
    "smaller step, a narrower simp set, a bounded search) before checking it again."
)

STEP_TIMEOUT_TEXT = (
    "stopped by the server's step time limit: this command ran longer than {limit:.0f} s "
    "(error_kind=step_timeout). It is not run again while it and the text before it are "
    "unchanged: replace it (a simpler method, a smaller step, or sorry)."
)
IMPORT_STEP_TIMEOUT_TEXT = (
    "stopped by the server's step time limit for imported files: the command at line {line} of "
    "{file} ran longer than {limit:.0f} s (error_kind=step_timeout). It is not run again while "
    "it and the text before it are unchanged: replace it in that file (a simpler method, a "
    "smaller step, or sorry)."
)
ERROR_KIND_STEP_TIMEOUT = "step_timeout"


def parse_heap(text: str) -> Dict[str, int]:
    """``key=value`` lines of ``ml_heap`` as integers (unparseable values dropped)."""
    out: Dict[str, int] = {}
    for line in (text or "").splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        try:
            out[key.strip()] = int(float(value.strip()))
        except ValueError:
            continue
    return out


def heap_in_use(stats: Dict[str, int]) -> Optional[int]:
    """Bytes of heap in use after the last GC plus what was allocated since."""
    size = stats.get("size_heap")
    if size is None:
        return None
    return max(0, size - stats.get("size_heap_free_last_GC", 0))


def gc_count(stats: Dict[str, int]) -> int:
    return stats.get("full_GCs", 0) + stats.get("partial_GCs", 0)


_MAXHEAP_RE = re.compile(r"--maxheap[ =]+(\d+)\s*([KkMmGg]?)")


def effective_maxheap_mb(isabelle: Optional[str], default_mb: int) -> int:
    """The ``--maxheap`` the provers actually get (``isabelle getenv ML_OPTIONS``; the
    user settings may differ from ISABELLE_ML_MAXHEAP_MB, ensure_settings.sh keeps an
    existing value). Poly/ML reads a bare number as MB. ``default_mb`` when unknown."""
    if not isabelle:
        return default_mb
    try:
        out = subprocess.run([isabelle, "getenv", "-b", "ML_OPTIONS"], capture_output=True,
                             text=True, timeout=30, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return default_mb
    m = _MAXHEAP_RE.search(out or "")
    if not m:
        return default_mb
    n, unit = int(m.group(1)), m.group(2).upper()
    return {"K": n // 1024, "G": n * 1024}.get(unit, n)


class MemoryGuard:
    """The periodic check (see the module docstring); one per server."""

    def __init__(self, session_manager: Any, maxheap_mb: int,  # pylint: disable=too-many-arguments
                 fraction: float = Memory.GUARD_HEAP_FRACTION,
                 interval_s: float = Memory.GUARD_INTERVAL_S,
                 step_limit_s: float = Memory.STEP_TIME_LIMIT_S,
                 import_step_limit_s: float = Memory.IMPORT_STEP_TIME_LIMIT_S) -> None:
        self.sm = session_manager
        self.maxheap_mb = maxheap_mb
        self.fraction = fraction
        self.interval_s = interval_s
        self.limit_bytes = int(maxheap_mb * fraction * 1024 * 1024)
        self.step_limit_s = step_limit_s
        self.import_step_limit_s = max(step_limit_s, import_step_limit_s)
        self._task: Optional[asyncio.Task] = None
        self.events: List[Dict[str, Any]] = []  # last actions, for logs/tests

    def start(self) -> None:
        if self._task is None and self.interval_s > 0:
            logger.info("memory guard on: every %.0f s, limit %d MB (%.0f%% of --maxheap %d MB); "
                        "step time limit %s", self.interval_s, self.limit_bytes // 2**20,
                        self.fraction * 100, self.maxheap_mb,
                        f"{self.step_limit_s:.0f} s" if self.step_limit_s > 0 else "off")
            self._task = asyncio.get_running_loop().create_task(self._loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.interval_s)
            try:
                await asyncio.to_thread(self.tick)
            except Exception:  # pylint: disable=broad-exception-caught
                logger.exception("memory guard check failed")  # the loop must never die

    def _sessions(self) -> List[Any]:
        lock = getattr(self.sm, "_lock", None)
        lru = getattr(self.sm, "_lru", {})
        if lock is None:
            return list(lru.values())
        with lock:
            return list(lru.values())

    def tick(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """One check of every open session; the actions taken."""
        now = time.time() if now is None else now
        actions = []
        for session in self._sessions():
            if getattr(session, "status", None) == SessionStatus.CLOSED:
                continue
            for check in (self.check, self.check_steps):
                try:
                    action = check(session, now)
                except Exception:  # pylint: disable=broad-exception-caught
                    logger.exception("memory guard: session %s", getattr(session, "session_id", "?"))
                    continue
                if action:
                    actions.append(action)
        self.events = (self.events + actions)[-50:]
        return actions

    def check(self, session: Any, now: float) -> Optional[Dict[str, Any]]:
        backend = getattr(session, "backend", None)
        if backend is None:
            return None
        stats = parse_heap(str(backend.raw.ml_heap() or ""))
        session.guard_heap = stats
        used = heap_in_use(stats)
        hold = getattr(session, "guard_hold_gc", None)
        if hold is not None:
            if gc_count(stats) <= hold:
                return None  # no GC since the cancel: the figures are the cancelled work's
            session.guard_hold_gc = None
        if used is None or used <= self.limit_bytes:
            return None
        cancelled = int(session.cancel_attempts("memory")) if hasattr(session, "cancel_attempts") else 0
        lines: List[Dict[str, Any]] = []
        if cancelled == 0:
            session.memory_cancel_at = now  # before the cancel: a report built meanwhile sees it
            lines = json.loads(str(backend.raw.cancel_running_commands() or "[]"))
            marked = getattr(session, "memory_cancelled_lines", None) or set()
            session.memory_cancelled_lines = marked | {
                int(c["line"]) for c in lines if not c.get("file")}  # an imported file has its own lines
            _remember(session, lines, ERROR_KIND_MEMORY)
        if not cancelled and not lines:
            return None
        session.guard_hold_gc = gc_count(stats)
        action = {"session_id": str(session.session_id), "at": now, "heap_in_use_mb":
                  round(used / 2**20), "limit_mb": self.limit_bytes // 2**20,
                  "candidates_cancelled": cancelled, "commands_cancelled": lines}
        logger.warning("memory guard: session %s heap in use %d MB > %d MB; cancelled %d "
                       "candidate(s), commands %s", session.session_id, action["heap_in_use_mb"],
                       action["limit_mb"], cancelled, lines)
        return action

    def check_steps(self, session: Any, now: float) -> Optional[Dict[str, Any]]:
        """The step time limit: cancel the commands of the file and of its imported files seen
        running for their limit."""
        backend = getattr(session, "backend", None)
        if backend is None or self.step_limit_s <= 0:
            return None
        running = json.loads(str(backend.raw.running_commands() or "[]"))
        # each run of a command is timed by its executions: a command run again after an
        # edit before it keeps its id but gets new execs, so it starts again from zero
        seen = getattr(session, "step_seen", None) or {}
        runs = {(int(c["id"]), tuple(sorted(int(e) for e in c.get("execs") or ()))): c
                for c in running}
        seen = {key: seen.get(key, now) for key in runs}
        session.step_seen = seen
        over = sorted({int(runs[key]["id"]) for key, since in seen.items()
                       if now - since >= self._limit_of(runs[key])})
        if not over:
            return None
        cancelled = json.loads(str(backend.raw.cancel_commands(",".join(map(str, over))) or "[]"))
        if not cancelled:
            return None
        for c in cancelled:
            _remember(session, [c], ERROR_KIND_STEP_TIMEOUT, self._limit_of(c))
        action = {"session_id": str(session.session_id), "at": now,
                  "step_limit_s": self.step_limit_s, "commands_cancelled": cancelled}
        logger.warning("step time limit: session %s cancelled %s (limit %.0f s, imported files "
                       "%.0f s)", session.session_id, cancelled, self.step_limit_s,
                       self.import_step_limit_s)
        return action

    def _limit_of(self, command: Dict[str, Any]) -> float:
        return self.import_step_limit_s if command.get("file") else self.step_limit_s

    def cancel_text(self) -> str:
        return MEMORY_CANCEL_TEXT.format(pct=round(self.fraction * 100),
                                         limit_mb=self.maxheap_mb)


GUARD: Optional[MemoryGuard] = None  # set by main.py


def _text() -> str:
    return GUARD.cancel_text() if GUARD is not None else MEMORY_CANCEL_TEXT.format(
        pct=round(Memory.GUARD_HEAP_FRACTION * 100), limit_mb=Memory.ML_MAXHEAP_MB)


# PIDE command id -> why it was cancelled (and the step time limit it ran into), for every session: with one prover per task group, a file
# can be in the documents of several sessions, and the one that cancelled a command need not be the
# one that reports it. Ids are unique in the gateway's process. The oldest are dropped.
_CANCELLED: Dict[int, Tuple[str, Optional[float]]] = {}
_CANCELLED_MAX = 10000


def _remember(session: Any, cancelled: List[Dict[str, Any]], kind: str,
              limit_s: Optional[float] = None) -> None:
    """Record why the commands (``{id, ...}`` from the backend) were cancelled."""
    reasons = dict(getattr(session, "cancelled_why", None) or {})
    for c in cancelled:
        if c.get("id") is not None:
            reasons[int(c["id"])] = kind
            _CANCELLED[int(c["id"])] = (kind, limit_s)
    while len(_CANCELLED) > _CANCELLED_MAX:
        _CANCELLED.pop(next(iter(_CANCELLED)))
    session.cancelled_why = reasons


def step_limit_s() -> Optional[float]:
    """The server's step time limit in seconds; None when there is none."""
    limit = GUARD.step_limit_s if GUARD is not None else Memory.STEP_TIME_LIMIT_S
    return float(limit) if limit and limit > 0 else None


def _why(command_id: Any) -> Optional[str]:
    return _CANCELLED.get(int(command_id or 0), (None, None))[0]


def _step_text(command_id: Any = None, line: Any = None, file: Optional[str] = None) -> str:
    """The message of a step stopped at its limit; ``file`` for a step of an imported file."""
    limit = _CANCELLED.get(int(command_id or 0), (None, None))[1] or step_limit_s() or 0
    if file:
        return IMPORT_STEP_TIMEOUT_TEXT.format(line=line, file=file, limit=limit)
    return STEP_TIMEOUT_TEXT.format(limit=limit)


def _interrupted(cmd: Dict[str, Any]) -> bool:
    return any("interrupt" in str(m.get("text", "")).lower() for m in cmd.get("messages") or [])


def _add_message(cmd: Dict[str, Any], text: str) -> None:
    msgs = list(cmd.get("messages") or [])
    if not any(m.get("text") == text for m in msgs):
        msgs.append({"sev": "error", "text": text})
    cmd["messages"] = msgs


def annotate_report(session: Any, report: Optional[Dict[str, Any]],
                    started_at: float) -> Optional[str]:
    """Mark the commands of a document report that the server cancelled, with the reason:
    the memory guard or the step time limit. A failed command whose PIDE id was cancelled
    (``cancelled_why``), a failed command at a line the memory guard cancelled, or (memory
    cancel during this request) a failed command whose message is an interrupt gets the
    reason's message, and ``report["error_kind"]`` is set ("memory" before "step_timeout").
    A cancelled command is forgotten once it reports ``ok`` (edited, re-run); while it shows
    ``running`` (a report taken just before the cancel took effect) or is absent, the mark
    stays. PIDE marks a cancelled command failed without a message of its own, so the
    server's message is what the client sees. Returns the error kind, or None."""
    lines = getattr(session, "memory_cancelled_lines", None) or set()
    reasons = dict(getattr(session, "cancelled_why", None) or {})
    during = memory_kind_since(session, started_at) is not None
    if not report or (not lines and not reasons and not during and not _CANCELLED):
        return None
    kinds = set()
    still = set(lines)
    for entry in report.get("imports") or []:  # imported files synced with this one
        for err in entry.get("errors") or []:
            reason = None if err.get("text") else _why(err.get("id"))
            if reason:
                kinds.add(reason)
                err["text"] = (_step_text(err.get("id"), err.get("line"), entry.get("file"))
                               if reason == ERROR_KIND_STEP_TIMEOUT else _text())
    for cmd in report.get("commands") or []:
        line = cmd.get("node_line") or cmd.get("line")
        cid = cmd.get("id")
        reason = reasons.get(int(cid)) if cid is not None else None
        if reason is None and cmd.get("canceled"):  # by another session with this file
            reason = _why(cid)
        if cmd.get("status") == "failed":
            if reason == ERROR_KIND_STEP_TIMEOUT:
                _add_message(cmd, _step_text(cid))
                kinds.add(ERROR_KIND_STEP_TIMEOUT)
            elif reason == ERROR_KIND_MEMORY or line in lines or (during and _interrupted(cmd)):
                _add_message(cmd, _text())
                kinds.add(ERROR_KIND_MEMORY)
        elif cmd.get("status") == "ok":
            still.discard(line)
            if cid is not None:
                reasons.pop(int(cid), None)
    session.memory_cancelled_lines = still
    session.cancelled_why = reasons
    kind = ERROR_KIND_MEMORY if ERROR_KIND_MEMORY in kinds else (
        ERROR_KIND_STEP_TIMEOUT if kinds else None)
    if kind:
        report["error_kind"] = kind
    return kind


def memory_kind_since(session: Any, started_at: float) -> Optional[str]:
    """``"memory"`` when the guard cancelled this session's commands since ``started_at``."""
    at = getattr(session, "memory_cancel_at", None)
    return ERROR_KIND_MEMORY if at is not None and float(at) >= started_at else None
