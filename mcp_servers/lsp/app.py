"""Isabelle Pool Server LSP-like MCP server (file-sync workflow).

Tools wrap PoolAsyncClient only — no direct HTTP, no server-core edits.
State is keyed by canonical FILE PATH (the agent never sees session ids).

SYNC MODEL (copied buffer): the MCP never writes files. Every file-scoped tool
re-reads the file from disk first; if it changed on disk since the last sync,
the new text is pushed to the file's session via load_document(report=true)
before answering. isabelle_multi_attempt runs its candidates as overlay queries in
the file's own session (attempt_tools.py; no text edits); isabelle_run_code runs on a
scratch session and never touches the file session.

POSITIONS: all lines/columns are 1-based; columns are UTF-16 units (LSP
convention, same as editors and the server's report ranges).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import httpx

from ..common import dump_json as _j
from ..common import translate_http_error
from .config import Config
from .reminders import add_reminder
from .scratch_names import rename_header, scratch_name
from .pool import field_for, header_fields, header_text

from .attempt_tools import isabelle_multi_attempt  # noqa: F401  (registers it on `mcp`)
from . import check_state
from . import fill_tools  # noqa: F401  (registers the fill_sorries tools on `mcp`)
from . import memory_tools  # noqa: F401  (registers the memory tools on `mcp`)
from .server import ALWAYS_LOAD, TOOLS, _attach_still_running, _bound, _bound_synced, mcp, pool, synced_tool, tool  # noqa: F401


# isabelle_sledgehammer: the provers' time limit is capped here (plan C2).
SLEDGEHAMMER_MAX_S = 120
# isabelle_query: the largest time limit of one query (below Config.HTTP_TIMEOUT).
QUERY_MAX_S = 600.0


# ------------------------------------------------------------------ lifecycle


@tool(meta=ALWAYS_LOAD)
async def isabelle_open(
    file_path: str, task_group: Optional[str] = None,
    heap_session: Optional[str] = None, label: Optional[str] = None,
) -> str:
    """Bind a .thy file to a proof session (auto-created on first tool use with
    defaults — call explicitly to choose a task group / heap).

    task_group: heap-pool group (default @TASK_GROUP@). heap_session: name of a
    READY heap (build one first with isabelle_build_heap) whose theories the
    file imports qualified (e.g. `imports "MySession.Bar"`). The file is synced
    immediately; the response carries the initial report summary. On a file that
    is open already, another task_group or heap_session moves it to a new session
    there (`moved` says so); without them it stays on the heap it has (to leave
    the heap: isabelle_close, then open it without heap_session).
    """
    binding, reloaded = await _bound_synced(file_path, task_group, heap_session, label)
    rep = binding.last_report or {}
    moved, binding.moved = binding.moved, None
    return _attach_still_running(_j({
        **({"moved": moved} if moved else {}),
        **check_state.summary(binding.verdict),
        "opened": binding.file_path,
        "task_group": binding.task_group,
        "heap_session": binding.heap_session,
        "synced": reloaded,
        "proof_open": rep.get("proof_open"),
        "commands": len(rep.get("commands", []) or []),
        "error": rep.get("error"),
    }), file_path)


@tool()
async def isabelle_close(file_path: str, destroy: bool = False) -> str:
    """Release the file's session and unbind. With destroy=true (or the
    ISABELLE_MCP_LSP_CLOSE_DESTROYS env), the session is torn down immediately
    instead of released warm back to the pool — the sanctioned way to free a
    multi-GB session (do this when a MEMORY REMINDER or memory_pressure advice
    asks you to free memory). Reopening the file afterwards rebinds transparently."""
    destroyed = destroy or Config.CLOSE_DESTROYS
    closed = await pool.close_binding(file_path, destroy=destroyed)
    return _j({"closed": closed, "destroyed": destroyed, "file": file_path})


@tool()
async def isabelle_sync(file_path: str) -> str:
    """Force a disk → session re-sync check. Normally implicit: every file-scoped
    tool syncs before answering. Returns the `state` of the file (as
    isabelle_diagnostic_messages) and whether a reload happened."""
    binding, reloaded = await _bound_synced(file_path)
    rep = binding.last_report or {}
    return _attach_still_running(_j({
        **check_state.summary(binding.verdict),
        "synced": reloaded,
        "proof_open": rep.get("proof_open"),
        "error": rep.get("error"),
        "stuck_line": rep.get("timed_out") and rep.get("commands") and
            next((c.get("line") for c in rep.get("commands", []) if c.get("status") == "running"), None),
    }), file_path)


# ------------------------------------------------------------- read-only tools

def _file_used_sorry(rep: Dict[str, Any]) -> Optional[bool]:
    """Whether the file's last report shows an executed `sorry`/`oops`: the backend lists their
    lines for the WHOLE file (`sorry_lines`), whereas `used_sorry` covers only the commands the
    last (possibly incremental) check re-processed."""
    lines = rep.get("sorry_lines")
    return rep.get("used_sorry") if lines is None else bool(lines)


@synced_tool(meta=ALWAYS_LOAD)
async def isabelle_diagnostic_messages(file_path: str, severity: Optional[str] = None) -> str:
    """Per-command diagnostics of the file as the prover sees it: for every
    command with an error/warning message — its line, column range, kind,
    status (ok/failed/running/unprocessed), severity, and text.

    severity: 'error' | 'warning' | None (both).

    Read `state` first. @STATES@

    A file is proved only when `state` is `clean` (`success` says the same). used_sorry is true iff
    a `sorry` or `oops` of the file was executed; `imported_files` lists the theories imported from
    source with errors, unfinished commands or a `sorry` (severity does not filter it). A
    `sorry` in a comment, or in a proof that was not reached, does not count. Automation
    that emits long warnings (such as `crush_base`) makes the full list long: pass
    severity='error' to read only the errors.
    `heap_outdated` names files of the heap that were edited after it was built: those edits are
    not in effect until the heap is rebuilt."""
    binding, _ = await _bound_synced(file_path)
    rep = binding.last_report or {}
    out = []
    for cmd in rep.get("commands", []) or []:
        rng = cmd.get("range") or {}
        start = rng.get("start") or {}
        end = rng.get("end") or {}
        for msg in cmd.get("messages") or []:
            sev = msg.get("sev")
            if severity and sev != severity:
                continue
            out.append({
                "line": cmd.get("line"),
                "node_line": cmd.get("node_line"),
                "col": start.get("col"),
                "end_line": end.get("line"),
                "end_col": end.get("col"),
                "kind": cmd.get("kind"),
                "status": cmd.get("status"),
                "severity": sev,
                "text": msg.get("text"),
            })
    result: Dict[str, Any] = {
        **check_state.summary(binding.verdict),
        "messages": out,
        "proof_open": rep.get("proof_open"),
        "used_sorry": _file_used_sorry(rep),
    }
    if rep.get("error_kind"):  # "memory" (memory guard) / "prover_died" (hard limit)
        result["error_kind"] = rep["error_kind"]
        if rep.get("error"):
            result["error"] = rep["error"]
    elif rep.get("error") and not out:  # e.g. a header or an import that cannot be loaded
        result["error"] = rep["error"]
    if not rep:
        result["note"] = "no report yet — call isabelle_sync first"
    return _j(result)


@synced_tool(meta=ALWAYS_LOAD)
async def isabelle_goal(file_path: str, line: int) -> str:
    """Goal state before/after the command containing `line` (1-based):
    {found, command, goals_before, goals_after}. The right call before writing
    the next proof step.

    The command is the one that STARTS at the first non-blank character of the line (an
    indented `apply` is found on its own line); a line inside a multi-line command, a blank
    line or a comment maps to the command before it, and `command.range` says which one it
    is. goals_before is the proof state after the previous command, goals_after the state
    after this one — each one text with all subgoals, empty outside a proof and for a
    command that failed. If the server does not record proof states (it was started with
    ISABELLE_SHOW_STATES=false) the result carries an error saying so instead of empty
    goals.

    To see the goals a step has to prove, ask the line of that step (an `apply`, a `by`, a
    `sorry`): its goals_before are the goals still open. Do not ask the `qed` or `done` that
    ends the proof: after a `sorry` no goals are left there, and the goals_before of a `qed`
    are the state of the proof block (the `this:` facts and the goal it closes). """
    binding, _ = await _bound_synced(file_path)
    return _j(await pool.call(
        binding, lambda c, sid: c.goals_at_line(sid, line, lease_id=binding.lease_id)))


@synced_tool()
async def isabelle_command_at_line(file_path: str, line: int) -> str:
    """The command containing `line`: {found, kind, source, range} — jEdit cursor
    semantics (comment/blank lines map to the preceding command). """
    binding, _ = await _bound_synced(file_path)
    return _j(await pool.call(
        binding, lambda c, sid: c.command_at_line(sid, line, lease_id=binding.lease_id)))


@synced_tool()
async def isabelle_proof_state(file_path: str) -> str:
    """Tip proof state of the synced file: subgoals, proof_finished, pending_qed.
    """
    binding, _ = await _bound_synced(file_path)
    return _j(await pool.call(
        binding, lambda c, sid: c.get_proof_state(sid, lease_id=binding.lease_id)))


@synced_tool()
async def isabelle_source(file_path: str) -> str:
    """The theory source as the prover sees it (post-sync). """
    binding, _ = await _bound_synced(file_path)
    return _j(await pool.call(
        binding, lambda c, sid: c.get_source(sid, lease_id=binding.lease_id)))


@synced_tool()
async def isabelle_query(file_path: str, query: str, timeout_s: float = 60) -> str:
    """Run `query`, ONE read-only Isabelle command (for example `find_theorems "rev (rev _)"`),
    against the file's synced state and return its output. Allowed command families (enforced server-side):
    thm / term / prop / typ / prf / full_prf, find_theorems / find_consts /
    find_*, and any print_* inspector (print_theorems, print_facts,
    print_statement, print_simpset, ...), plus any command the server's operator
    allows in addition (ISABELLE_DIAGNOSTIC_EXTRA_COMMANDS, for example an export
    command that writes a file). Code-executing / IO commands (ML, setup,
    *_file, ...) are rejected. Transient: the proof script is untouched.
    Only the query's own output is returned, and `success` and `error` concern the
    query alone: messages of the other commands of the file (warnings, output) are not
    included.

    The query runs at the end of the file, after its commands: before the file's final
    `end`, or appended after the last command when the file does not end with `end`. A
    `context ... begin ... end` or locale block that is already closed at that point is
    outside the query, so name its facts and constants as the theory knows them, qualified
    by the locale or named context (`thm my_locale.my_def`, `thm_oracles my_locale.my_lemma`;
    the short name gives `Undefined fact`); a block still open at the end of the file is
    inside it. While commands of the file are not finished, or wait for a file it imports, the
    query is not run: the answer (error `not_finished`) names them. `timeout_s` is the time limit of
    the query itself (seconds, default 60, at most 600).
    """
    binding, _ = await _bound_synced(file_path, brief=True)
    waiting = check_state.blocks_queries(binding)
    if waiting:
        return _j({"success": False, "error": "not_finished", "output": None,
                   "detail": "The query was not run, because it runs after everything the file contains "
                             f"and imports, and that is not finished: {waiting}. Wait for it with "
                             "isabelle_diagnostic_messages, or change the command that does not end; "
                             "then ask again."})
    limit = max(1.0, min(float(timeout_s), QUERY_MAX_S))
    return _j(await pool.call(
        binding,
        lambda c, sid: c.diagnostic(sid, query, timeout=limit, lease_id=binding.lease_id)))


@synced_tool()
async def isabelle_local_facts(file_path: str) -> str:
    """Facts visible in the current proof context at the file tip
    (empty outside a proof). """
    binding, _ = await _bound_synced(file_path)
    return _j(await pool.call(
        binding, lambda c, sid: c.get_local_facts(sid, lease_id=binding.lease_id)))


@synced_tool()
async def isabelle_global_facts(file_path: str, limit: int = 100) -> str:
    """Theory-level facts visible at the file tip, sorted by name, capped at
    `limit`. """
    binding, _ = await _bound_synced(file_path)
    return _j(await pool.call(
        binding, lambda c, sid: c.get_global_facts(sid, limit=limit, lease_id=binding.lease_id)))


@synced_tool()
async def isabelle_hover_info(file_path: str, line: int, column: int) -> str:
    """Hover info for the symbol at (line, column): entity kind + type/statement,
    e.g. `constant "List.list.hd" :: nat list ⇒ nat`, `fact "My.thy.lemma"`,
    `command "lemma"`. {found, range, contents}. """
    binding, _ = await _bound_synced(file_path)
    return _j(await pool.call(
        binding, lambda c, sid: c.hover_at(sid, line, column, lease_id=binding.lease_id)))


@synced_tool()
async def isabelle_definition(file_path: str, line: int, column: int) -> str:
    """Go-to-definition for the symbol at (line, column). Targets are file
    positions (kind=file) for heap/distribution entities — the file may live in
    the container (e.g. /opt/isabelle/src/HOL/...) or the project dir — or
    in-node line ranges (kind=node) for entities defined in this file.
    """
    binding, _ = await _bound_synced(file_path)
    return _j(await pool.call(
        binding, lambda c, sid: c.definition_at(sid, line, column, lease_id=binding.lease_id)))


@synced_tool()
async def isabelle_sledgehammer(
    file_path: str, line: Optional[int] = None, subgoal: int = 1, timeout_s: int = 30,
) -> str:
    """Sledgehammer the open goal — at the file tip (no `line`) or at a specific
    1-based `line` (positioned; optional 1-based `subgoal`). `line` may be that of the
    `sorry` or `by` that has to prove the goal, or of the `lemma`, `have` or `apply`
    that leaves it. Returns proof-method
    suggestions; paste a suggestion verbatim into the file (or test it first
    with isabelle_multi_attempt). {found, results} or {found:false, error:'no
    open goal at line N'}. Runs in the file's own session. `timeout_s` is the
    provers' time limit: default 30, at most 120 (a larger value runs at 120).
    The server bounds concurrent sledgehammers globally.
    """
    timeout_s = max(1, min(int(timeout_s), SLEDGEHAMMER_MAX_S))
    binding, _ = await _bound_synced(file_path)
    if line is None:
        return _j(await pool.call(
            binding, lambda c, sid: c.sledgehammer(sid, timeout_s=timeout_s, lease_id=binding.lease_id)))
    return _j(await pool.call(
        binding,
        lambda c, sid: c.sledgehammer_at(sid, line, subgoal=subgoal, timeout_s=timeout_s,
                                         lease_id=binding.lease_id)))


# ------------------------------------------------------- checkpoints / history

@synced_tool()
async def isabelle_checkpoint(file_path: str) -> str:
    """Save a checkpoint of the file session's proof state; returns
    {checkpoint_id, timestamp}. """
    binding, _ = await _bound_synced(file_path)
    return _j(await pool.call(
        binding, lambda c, sid: c.save_checkpoint(sid, lease_id=binding.lease_id)))


@tool()
async def isabelle_restore(file_path: str, checkpoint_id: int) -> str:
    """Restore a previously saved checkpoint on the file session. """
    binding = await _bound(file_path)
    return _j(await pool.call(
        binding,
        lambda c, sid: c.restore_checkpoint(sid, checkpoint_id, lease_id=binding.lease_id)))


@tool()
async def isabelle_rollback(file_path: str) -> str:
    """Roll back the most recent edit on the file session. NOTE: a failed
    load/attempt never persists on the file session — rollback is only for
    retracting state created by checkpoints/exploration past the file tip.
    """
    binding = await _bound(file_path)
    try:
        return _j(await pool.call(
            binding, lambda c, sid: c.rollback(sid, lease_id=binding.lease_id)))
    except Exception as e:  # noqa: BLE001
        return _j({"success": False, "error": str(e)})


@tool()
async def isabelle_history(file_path: str) -> str:
    """Command history of the file session (commands executed since creation)."""
    binding = await _bound(file_path)
    return _j(await pool.call(
        binding, lambda c, sid: c.get_history(sid, lease_id=binding.lease_id)))


@synced_tool()
async def isabelle_last_report(file_path: str) -> str:
    """The `state` of the file (as isabelle_diagnostic_messages) and the report
    behind it: every command with its status and range. """
    binding, _ = await _bound_synced(file_path)
    kept = await pool.call(
        binding, lambda c, sid: c.get_last_report(sid, lease_id=binding.lease_id))
    state = check_state.summary(binding.verdict)
    return _j({**state, **kept, "report": {**(kept.get("report") or {}), "success": state["success"]}})


# ------------------------------------------------------------ scratch execution
# (isabelle_multi_attempt runs in the file's own session: attempt_tools.py)

@tool()
async def isabelle_run_code(
    chunk: str, imports: Optional[List[str]] = None,
    task_group: Optional[str] = None, heap_session: Optional[str] = None,
    timeout: Optional[float] = None,
) -> str:
    """Run an independent Isar snippet on a warm scratch session (never touches
    any file session). A chunk starting with `theory` is treated as a full .thy
    source; anything else runs as the body of a scratch theory importing
    `imports` (default ["Main"]). heap_session runs it in that heap's import
    context. Returns {state, success, output, error, failed commands}: `state` as
    isabelle_diagnostic_messages gives it, `clean` only when nothing below the
    snippet was made without a proof. A full source must end with `end`."""
    c = await pool.client()
    if imports:
        # An explicit list goes through the same server parse as a header, so
        # the session image is chosen by one definition (suggested_field).
        _, suggested = await header_fields(c, header_text(imports))
    else:
        imports, suggested = await header_fields(c, chunk)
        imports = imports or ["Main"]
    key = pool.scratch_key(task_group, heap_session, imports, field_for(suggested))
    budget = timeout or Config.ATTEMPT_TIMEOUT
    try:
        # The bracket ALWAYS returns the scratch slot (also on cancellation).
        async with pool.scratch_session(key) as (sid, lease):
            if chunk.lstrip().startswith("theory"):
                result = await c.load_document(
                    sid, rename_header(chunk, sid), report=True, timeout=budget, lease_id=lease)
            else:
                result = await c.load_document(
                    sid, chunk, thy_name=scratch_name("Scratch", sid), imports=imports or ["Main"],
                    report=True, timeout=budget, lease_id=lease)
        rep = result.get("report") or {}
        bad = [
            {"line": cmd.get("line"), "kind": cmd.get("kind"), "status": cmd.get("status"),
             "messages": "; ".join((m.get("text", "") or "")[:200]
                                   for m in (cmd.get("messages") or []))}
            for cmd in rep.get("commands", []) or []
            if cmd.get("status") in ("failed", "running")
        ]
        out = {
            **check_state.summary(result),
            "output": result.get("output"),
            "error": result.get("error"),
            "proof_open": rep.get("proof_open"),
            "used_sorry": rep.get("used_sorry"),
            "failed": bad,
        }
        add_reminder(out, rep.get("timed_out"), budget, "this snippet")
        return _j(out)
    except (
        httpx.HTTPStatusError
    ) as e:  # owner=None: single-agent server (see multi_attempt)
        return _j(
            {
                "success": False,
                **translate_http_error(
                    e, pool.registry, None, tools=TOOLS, idle_s=Config.ADVICE_IDLE_S
                ),
            }
        )
    except Exception as e:  # noqa: BLE001
        return _j({"success": False, "error": f"{type(e).__name__}: {e}"})


# ------------------------------------------------------------------ heap tools


async def _heap_call(request) -> str:
    try:
        return _j(await request)
    except Exception as e:  # noqa: BLE001
        status = getattr(getattr(e, "response", None), "status_code", None)
        detail = ""
        try:
            detail = e.response.json().get("detail", "")  # type: ignore[union-attr]
        except Exception:
            detail = str(e)
        return _j({"error": detail or type(e).__name__, "status_code": status})


@tool()
async def isabelle_build_heap(
    task_group: str, project: str, session_name: Optional[str] = None, replace: bool = False,
) -> str:
    """Build (or rebuild) the verified heap for a project dir (its top-level
    .thy files, or a session of its ROOT) under a task group — `isabelle build
    -b`; build passing IS the verification gate. The build runs on the server;
    this call answers within a minute. While `state` is `building` or `queued`,
    go on with other work and call it again later with the same arguments (it is
    the SAME build; nothing is started twice). Else it is built, or failed
    (`error`: every error line). While it runs: `elapsed_s`, the `theory` it works on, `build_log_tail`,
    `time_limit_s`. isabelle_cancel_build stops it. Then open files with
    isabelle_open(file_path, task_group=..., heap_session=<name>).
    Never set quick_and_dirty or skip_proofs, and leave no `sorry` in it: no file
    on such a heap becomes `clean`.
    A session name can belong to one heap only: replace=True takes it from an
    older heap of the same task group (built from another directory).
    A build without room on the disk is refused, or fails, with the heaps that
    could be deleted (isabelle_delete_heap)."""
    c = await pool.client()
    return await _heap_call(c.heap_build(task_group, project, session_name=session_name, replace=replace))


@tool()
async def isabelle_cancel_build(
    task_group: str, project: str, session_name: Optional[str] = None,
) -> str:
    """Stop a queued or running heap build (isabelle_build_heap) with all its
    processes, for example when a proof in it does not end or its sources
    changed. session_name is needed only when several run for the directory."""
    c = await pool.client()
    return await _heap_call(c.heap_cancel(task_group, project, session_name=session_name))


@tool()
async def isabelle_delete_heap(
    task_group: str, project: str, session_name: Optional[str] = None,
) -> str:
    """Delete a heap that isabelle_build_heap built for this task group, with its
    files, to free disk space (`freed_mb`, `disk`). Refused while an open file,
    another heap or a running build uses it: the answer names them with the call
    that ends each use. isabelle_heap_status lists the heaps with their size.
    session_name is needed only when the directory has several heaps."""
    c = await pool.client()
    return await _heap_call(c.heap_delete(task_group, project, session_name=session_name))


@tool()
async def isabelle_heap_status(
    task_group: Optional[str] = None, project: Optional[str] = None,
    session_name: Optional[str] = None,
) -> str:
    """Heap status. With project (+task_group; +session_name when the directory
    has several heaps): `state` (queued | building | built | stale | failed),
    `message`, `changed_files`, the live log tail of a running build, and the
    full manifest (theory files with digests, ROOT text, fingerprint).
    Each heap has its `size_mb` on disk, and `disk` is the free space of the
    volume the heaps are on; isabelle_delete_heap frees the space of a heap.
    Otherwise: the pool listing (one group, or all groups) PLUS
    `available_heaps` — every base session image on disk (HOL-Analysis,
    distribution heaps, pool-built), so you can see what sessions can start
    from before naming heap_session/field anywhere."""
    c = await pool.client()
    if project is not None and task_group is not None:
        return await _heap_call(c.get_heap(task_group, project, session_name=session_name))
    listing = await c.list_heaps(task_group)
    try:
        listing["available_heaps"] = (await c.list_available_heaps()).get("heaps", [])
    except Exception:  # noqa: BLE001 -- pool listing alone is still useful
        listing["available_heaps"] = None
    return _j(listing)


def main() -> None:
    if Config.TRANSPORT == "streamable-http":
        mcp.run(transport="streamable-http")
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
