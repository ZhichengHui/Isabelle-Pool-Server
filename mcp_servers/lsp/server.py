"""The LSP MCP server object and the plumbing every tool module shares:
``mcp``, ``pool``, the memory-protocol tool names, the per-tool guard and the
``tool`` / ``synced_tool`` decorators. Tool modules (app.py, memory_tools.py)
import from here; nothing here imports them (split out of app.py at the
source-size gate — review d2bc679 S3).
"""

from __future__ import annotations

import functools
import json
from typing import Any, Awaitable, Callable, TypeVar

import httpx
from mcp.server.fastmcp import FastMCP

from ..common import ToolNames, dump_json, make_guard
from . import check_state, heap_state, opening
from .config import Config
from .reminders import reminder
from .pool import LspPool, canonical_path

_INSTRUCTIONS = f"""\
Isabelle Pool Server: checks Isabelle/HOL theory (.thy) files on warm Isabelle sessions. Use these \
tools to check proofs, read goals and find proofs while you edit a theory file. The file stays on \
disk: edit it with your own file tools; every tool that takes file_path re-reads the file and \
re-checks it before answering.

Key capabilities:
- Incremental checking: isabelle_open binds a file once; after an edit, isabelle_diagnostic_messages, \
isabelle_goal and isabelle_proof_state re-check only from the first changed command on, which is much \
faster than a batch build of the whole theory.
- A file is proved only when `state` is `clean` (isabelle_diagnostic_messages); every other state says \
in state_detail why not and which call helps.
- Trying proofs without editing the file: isabelle_multi_attempt checks several candidate proofs at \
one line in parallel in the file's own session (from the proof state at that line, without \
re-checking the file), each with its own time limit (default: the server's step time limit, else 30 s).
- Finding proofs: isabelle_sledgehammer runs sledgehammer on one goal (default 30 s, at most 120 s); \
isabelle_fill_sorries runs it on every sorry of the file in the background.
- Blocked checks: a check waits at most {Config.LOAD_TIMEOUT:.0f} s; if commands are still running \
then, the result carries still_running with their lines. A file that is not open after \
{opening.limit():.0f} s is answered with still_opening and what it waits for: call again.
- Step time limit (when the server has one): a command of the file that runs longer is stopped and \
reported failed (error_kind step_timeout, with its line). It runs again, up to the limit, after every \
change of the file: replace such a step at once, like a failed one.
- Heaps: isabelle_build_heap answers within a minute. While its `state` is `building` or `queued`, go on \
with other work and call it again later; isabelle_cancel_build stops it. Never build a heap with \
quick_and_dirty, skip_proofs or a `sorry` in it: no file on it becomes `clean`. When imported files were checked again without \
a change, heap_note names them and the call that ends it: make that call. isabelle_open with another \
heap_session moves an open file. isabelle_heap_status shows the size of the heaps and the free disk \
space; isabelle_delete_heap frees the space of a heap that nothing uses.
- Inspection: isabelle_query (thm, term, find_theorems, ...), local and global facts, definitions, \
hover information; checkpoints; memory tools (isabelle_memory_status, isabelle_release_idle).
- Memory limits: a candidate or command that makes the session's ML heap exceed 75% of its limit is \
cancelled (candidates: cancelled_memory; commands: an error saying the memory guard stopped it); a \
session whose processes exceed their hard limit is ended (prover_died) and the next call opens the \
file again. Change such a step; do not retry it unchanged."""

mcp = FastMCP(
    "isabelle-pool-server-lsp", instructions=_INSTRUCTIONS, host=Config.HOST, port=Config.PORT,
    stateless_http=Config.STATELESS_HTTP,
)
pool = LspPool()

# `_meta` of the tools that Claude Code should load upfront even when it defers MCP tools behind
# tool search: the ones used on nearly every turn of editing a theory.
ALWAYS_LOAD = {"anthropic/alwaysLoad": True}

# Memory protocol (plan §2.C, owner decisions D3/D4): the server reports FACTS
# (503 bodies with an `error` key, the X-Memory-State header, /api/v1/memory);
# this server words the advice and names its own tools. Every tool is wrapped:
# an HTTP error becomes structured JSON with advice; while the server is at
# warning/critical a MEMORY REMINDER is attached to results and the idle warm
# scratch sessions are closed first (the MCP frees its own before asking).
TOOLS = ToolNames(
    release_idle="isabelle_release_idle()",
    close="isabelle_close(file_path, destroy=true)",
    list_sessions="isabelle_list_sessions()",
    memory_status="isabelle_memory_status()",
    reopen="the next file-scoped call reopens it automatically",
)
_guard = make_guard(
    registry=pool.registry,
    tools=TOOLS,
    get_client=pool.client,
    owner_of=lambda args, kwargs: None,
    idle_s=Config.ADVICE_IDLE_S,
    # Retire idle warm scratch sessions by tier (review d2bc679 S1): at
    # warning only those idle >= ADVICE_IDLE_S, at critical every idle one.
    on_reminder=lambda state: pool.retire_idle_scratch(
        0.0 if state == "critical" else float(Config.ADVICE_IDLE_S)
    ),
)


_F = TypeVar("_F", bound=Callable[..., Awaitable[Any]])


def _answer_opening(fn: _F) -> _F:
    """A file that is not open in time is an answer, not a tool failure (opening.py)."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except opening.StillOpening as e:
            return dump_json(e.info)
        except httpx.TimeoutException as e:  # its own text is empty
            return dump_json({
                "state": check_state.CHECKING,
                "error": "server_timeout",
                "detail": f"The Isabelle Pool Server did not answer a request within "
                          f"{Config.HTTP_TIMEOUT:.0f} s ({type(e).__name__}), so there is no result: "
                          "the server or its gateway hangs or is overloaded. Try again once; if it "
                          "happens again, go on with work that needs no prover, and try again later."})

    return wrapper  # type: ignore[return-value]


def _fill_doc(fn: Any) -> None:
    """What a description says about this configuration: a docstring cannot compute it."""
    fn.__doc__ = (fn.__doc__ or "").replace("@STATES@", check_state.STATES).replace(
        "@TASK_GROUP@", repr(Config.DEFAULT_TASK_GROUP))


def tool(**kw: Any) -> Callable[[_F], _F]:
    """`@mcp.tool()` + the memory guard (see TOOLS)."""

    def deco(fn: _F) -> _F:
        _fill_doc(fn)
        return mcp.tool(**kw)(_guard(_answer_opening(fn)))  # type: ignore[no-any-return]

    return deco


_SYNC_NOTE = (
    "The file is re-read from disk and re-synced to its session before "
    "answering if it changed (the MCP never writes files). Positions are "
    "1-based line/col, UTF-16 columns."
)


def synced_tool(**kw):
    """`@mcp.tool()` for file-scoped tools: appends _SYNC_NOTE to the REAL
    docstring. (A triple-quoted string + _SYNC_NOTE EXPRESSION is not a docstring — the
    function's __doc__ was None and the tool shipped with an EMPTY description,
    i.e. no instructions for the agent — caught by tests/test_mcp_tools_smoke.py.)"""

    def deco(fn):
        _fill_doc(fn)
        fn.__doc__ = (fn.__doc__ or "").rstrip() + " " + _SYNC_NOTE

        @functools.wraps(fn)
        async def with_running(*args: Any, **kwargs: Any) -> Any:
            out = await fn(*args, **kwargs)
            file_path = kwargs.get("file_path", args[0] if args else None)
            return _attach_still_running(out, file_path)

        return mcp.tool(**kw)(_guard(_answer_opening(with_running)))

    return deco


RUNNING_FOR_NOTE = (
    "running_for_s is the time since the command itself began to run, not the time of the check: "
    "a small number means that the check ended while a short step was running, not that the step "
    "is slow. null means that its start is not known.")


def _attach_still_running(out: Any, file_path: Any) -> Any:
    """If the file's last sync timed out with commands still running, add them
    to a JSON-object result as `still_running` (line, kind, running_for_s), so
    the agent sees which command blocks the check instead of an empty report."""
    if not isinstance(out, str) or not isinstance(file_path, str):
        return out
    binding = pool.peek_binding(file_path)
    running = pool.running_commands(binding) if binding is not None else []
    note = None
    if binding is not None and not getattr(binding, "heap_note_shown", False):
        note = getattr(binding, "heap_note", None)
    imported = (getattr(binding, "last_report", None) or {}).get("imports") if binding else None
    outdated = getattr(binding, "heap_outdated", None)
    if not running and not note and not imported and not outdated:
        return out
    try:
        result = json.loads(out)
    except ValueError:
        return out
    if not isinstance(result, dict):
        return out
    if note:  # the first result after the binding was made: why the open was slow (heap_notes.py)
        result["heap_note"] = note
        binding.heap_note_shown = True
    if outdated:
        heap_state.attach(result, outdated)
    if imported:
        _attach_imported_files(result, imported)
    if not running:
        return dump_json(result)
    limit = getattr(binding, "step_time_limit_s", None)
    if limit:  # the server stops a step at its limit: no reminders, the note says when
        result["still_running"] = running
        result["still_running_note"] = (
            f"The last check of this file stopped after {Config.LOAD_TIMEOUT:.0f} s because these "
            "commands were still running: their results are missing, and the results of other "
            f"commands may be incomplete. The server stops a command that runs longer than {limit:.0f} s "
            "and reports it failed (error_kind step_timeout); check the file again to see whether "
            "each one finished or was stopped. " + RUNNING_FOR_NOTE
        )
        return dump_json(result)
    for cmd in running:
        if cmd["running_for_s"] is None:
            continue
        r = reminder(cmd["running_for_s"], f"the command at line {cmd['line']} ({cmd['kind']})")
        if r:
            cmd["reminder"] = r["message"]
    shown = [c for c in running if "reminder" in c]
    if shown:  # the longest-running command's reminder, also at the top of the result
        result["reminder"] = max(shown, key=lambda c: c["running_for_s"])["reminder"]
    result["still_running"] = running
    result["still_running_note"] = (
        f"The last check of this file stopped after {Config.LOAD_TIMEOUT:.0f} s because these "
        "commands were still running: their results are missing, and the results of other "
        "commands may be incomplete. A command that runs longer than a check waits is not "
        "necessarily stuck. " + RUNNING_FOR_NOTE + " Compare it with the "
        "time the step may take and check again while it is below. A command that keeps "
        "running (e.g. metis or auto that does not terminate) makes every check of the file "
        "wait this long until it is changed, and every isabelle_query on the file waits for it."
    )
    return dump_json(result)


def _attach_imported_files(result: dict, entries: list) -> None:
    """MULTI_FILE: the imported files that are not clean: errors, unfinished commands, `sorry`."""
    shown = []
    for e in entries:
        item = {"file": e.get("file"), "status": e.get("status")}
        if e.get("errors_total"):
            item["errors_total"] = e["errors_total"]
            item["errors"] = [{k: v for k, v in x.items() if k != "id"} for x in e.get("errors") or []]
        if e.get("running"):
            item["running"] = [{"running_for_s": None, **c} for c in e["running"]]
        for key in ("commands_left", "sorry_lines"):
            if e.get(key):
                item[key] = e[key]
        shown.append(item)
    result["imported_files"] = shown
    if any(e.get("commands_left") for e in entries):
        result["imported_files_note"] = (
            "Imported files are still being checked. This goes on in the background; the next "
            "check of the file continues from there.")
        if any(e.get("running") for e in entries):
            result["imported_files_note"] += " " + RUNNING_FOR_NOTE


async def _bound(file_path: str, *how: Any):
    """get_binding within the time a call may wait for an open (opening.py)."""
    return await opening.bounded(
        pool, canonical_path(file_path), lambda: pool.get_binding(file_path, *how))


async def _bound_synced(file_path: str, *how: Any, brief: bool = False):
    """get_binding + sync — the preamble of every file-scoped tool, within the same time.
    `brief`: do not wait again for commands the last check left unfinished (LspPool.sync)."""

    async def work():
        binding = await pool.get_binding(file_path, *how)
        if how:  # isabelle_open: a file that is open already moves to the heap it names
            binding.moved = await heap_state.follow(pool, binding, *how[:2]) or binding.moved
        return binding, await (pool.sync(binding, brief=True) if brief else pool.sync(binding))

    return await opening.bounded(pool, canonical_path(file_path), work)
