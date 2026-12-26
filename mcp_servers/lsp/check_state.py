"""What the last check of an open file says as a whole: clean, errors, or not finished yet.

An unfinished check has no messages for what it has not reached, which reads like "nothing wrong"
or like a failure without a reason. `summary` puts the state in front of an answer and says, for
an unfinished check, what it waits for."""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Set, Tuple

CLEAN, ERRORS, CHECKING = "clean", "errors", "still checking"
BRIEF_S = 1.0  # a check that only looks how far the prover is
_SHOWN = 3
_OPEN = ("running", "unprocessed")


def running_keys(report: Dict[str, Any]) -> Set[Tuple[Any, ...]]:
    """One key per running command: (node_line, kind) in the file, (file, line, kind) in an import."""
    keys: Set[Tuple[Any, ...]] = {
        (c.get("node_line"), c.get("kind"))
        for c in report.get("commands") or [] if c.get("status") == "running"}
    for e in report.get("imports") or []:
        keys |= {(e.get("file"), c.get("line"), c.get("kind")) for c in e.get("running") or []}
    return keys


def _part(name: str, running: List[str], left: int) -> str:
    more = f" and {len(running) - _SHOWN} more" if running[_SHOWN:] else ""
    what = f"running: {', '.join(running[:_SHOWN])}{more}; " if running else ""
    return f"{name} ({what}{left} command{'' if left == 1 else 's'} left)"


def unfinished(binding: Any) -> Optional[str]:
    """What the last check did not finish, imported files first (the file waits for them):
    "/p/A.thy (running: line 7 `by` for 40 s; 12 commands left), ..."; None when it finished."""
    rep = binding.last_report or {}
    if not rep.get("timed_out"):
        return None
    if rep.get("error") and not rep.get("commands"):  # nothing read yet: the server says why
        return f"{binding.file_path} ({rep['error']})"
    now = time.monotonic()

    def running(cmd: Dict[str, Any], key: Tuple[Any, ...]) -> str:
        since = binding.running_since.get(key, now)
        return f"line {cmd.get('line')} `{cmd.get('kind')}` for {now - since:.0f} s"

    parts = []
    imports = [e for e in rep.get("imports") or [] if e.get("commands_left")]
    imports.sort(key=lambda e: not e.get("running"))
    for e in imports[:_SHOWN]:
        parts.append(_part(str(e.get("file")), [
            running(c, (e.get("file"), c.get("line"), c.get("kind"))) for c in e.get("running") or []
        ], e["commands_left"]))
    if imports[_SHOWN:]:
        parts.append(f"{len(imports) - _SHOWN} more imported files")
    own = [c for c in rep.get("commands") or [] if c.get("status") in _OPEN]
    if own or not parts:
        parts.append(_part(binding.file_path, [
            running(c, (c.get("node_line"), c.get("kind"))) for c in own if c.get("status") == "running"
        ], len(own)))
    return ", ".join(parts)


def blocks_queries(binding: Any) -> Optional[str]:
    """`unfinished`, when a command of the file itself is among it: a query runs after all of them.
    With only a proof of an imported file left (checked in parallel), the query can run: None."""
    rep = binding.last_report or {}
    own = rep.get("commands") or []
    if own and not any(c.get("status") in _OPEN for c in own):
        return None
    return unfinished(binding)


def _errors(rep: Dict[str, Any]) -> Tuple[int, int]:
    """Failed commands in the file, and in the files it imports."""
    return (sum(1 for c in rep.get("commands") or [] if c.get("status") == "failed"),
            sum(e.get("errors_total") or 0 for e in rep.get("imports") or []))


def summary(binding: Any) -> Dict[str, Any]:
    """`state` and `state_detail`, the first fields of an answer about the whole file."""
    rep = binding.last_report or {}
    own, imported = _errors(rep)
    found = f"{own} failed command(s) in this file, {imported} in imported files"
    if not rep:
        return {"state": CHECKING, "state_detail": "There is no check of this file yet: call again."}
    waiting = unfinished(binding)
    if waiting:
        so_far = f"Errors so far: {found}" if own or imported else "No errors so far"
        return {"state": CHECKING, "state_detail": (
            f"The check is not finished; it waits for {waiting}. {so_far}. This is not a result: it "
            "goes on in the background, call again to continue.")}
    if rep.get("success") and not own and not imported:
        return {"state": CLEAN}
    if own or imported:
        return {"state": ERRORS, "state_detail": f"The check is finished: {found}."}
    return {"state": ERRORS, "state_detail": (
        rep.get("error") or ("The check is finished, but a proof is still open at the end of the file."
                             if rep.get("proof_open") else "The check is finished without success."))}
