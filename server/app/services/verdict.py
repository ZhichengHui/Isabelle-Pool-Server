"""The verdict on a checked file: the ONE place that decides whether it may be called `clean`.

`clean` says: the file as it is on disk now, with the theories it imports as they are on disk now, was
checked to its final `end` without error, no proof was left out or left open, and nothing below it,
heaps included, was made without a proof. When one of these is not so, or not known, the state is
another one, with one sentence that says why and the call that helps. The facts come from the
backend's report, from the document (proof_facts.scala) and from the heap's build databases
(heap_changes.py); every tool shows this verdict and none derives its own."""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from server.app.core.config import Timeouts
from server.app.core.logging import get_logger
from server.app.services import heap_changes

logger = get_logger(__name__)

CLEAN, ERRORS, CHECKING = "clean", "errors", "still checking"
OUTDATED, INCOMPLETE, UNKNOWN = "outdated", "incomplete", "unknown"
_SHOWN = 3
_OPEN = ("running", "unprocessed")
_FACTS_S = 1.0  # the least time to look for theorems without proof; it goes on at the next check


@dataclass
class Checked:
    """What the session's last report is about."""

    path: Optional[str]  # the file; None: a text of the client (isabelle_run_code)
    text: str  # SHA1 of the text the client sent
    synced: bool  # the server read the file itself (session_files.py)
    whole: bool  # a whole theory, which must end with `end`; not the body of one


def digest(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "surrogatepass")).hexdigest()


def _some(items: Sequence[str]) -> str:
    return ", ".join(items[:_SHOWN]) + (f" and {len(items) - _SHOWN} more" if items[_SHOWN:] else "")


def _at(commands: List[Dict[str, Any]]) -> str:
    return _some([f"{c.get('file')} line {c.get('line')} `{c.get('kind')}`" for c in commands])


# ---------------------------------------------------------------- what is not finished


def _part(name: str, running: List[str], left: int) -> str:
    what = f"running: {_some(running)}; " if running else ""
    return f"{name} ({what}{left} command{'' if left == 1 else 's'} left)"


def unfinished(rep: Dict[str, Any], path: str) -> Optional[str]:
    """What the check did not finish, imported files first (the file waits for them):
    "/p/A.thy (running: line 7 `by` for 40 s; 12 commands left), ..."; None when it finished."""
    if not rep.get("timed_out"):
        return None
    if rep.get("error") and not rep.get("commands"):  # nothing read yet: the server says why
        return f"{path} ({rep['error']})"

    def running(cmd: Dict[str, Any]) -> str:
        seconds = cmd.get("running_for_s")  # None: the start is not known
        since = "" if seconds is None else f" for {seconds:.0f} s"
        return f"line {cmd.get('line')} `{cmd.get('kind')}`{since}"

    parts = []
    imports = [e for e in rep.get("imports") or [] if e.get("commands_left")]
    imports.sort(key=lambda e: not e.get("running"))
    for e in imports[:_SHOWN]:
        parts.append(_part(str(e.get("file")), [running(c) for c in e.get("running") or []],
                           e["commands_left"]))
    if imports[_SHOWN:]:
        parts.append(f"{len(imports) - _SHOWN} more imported files")
    own = [c for c in rep.get("commands") or [] if c.get("status") in _OPEN]
    if own or not parts:
        parts.append(_part(path, [running(c) for c in own if c.get("status") == "running"], len(own)))
    return ", ".join(parts)


# ---------------------------------------------------------------- the decision


def _outdated(facts: Dict[str, Any], heap: Dict[str, Any]) -> str:
    """The files whose present text was not checked, with the call that helps; "" when none."""
    parts = []
    if facts.get("changed"):
        parts.append(f"{_some(facts['changed'])} changed on disk after the check had read it, so this "
                     "is not a result for the present text: call again.")
    roots = [c["file"] for c in heap["changed"] if c["session"] == heap_changes.ROOTS]
    built = [c for c in heap["changed"] if c["session"] != heap_changes.ROOTS]
    if built:
        names = ", ".join(sorted({c["session"] for c in built}))
        parts.append(f"{_some([c['file'] for c in built])} differ from what the heap {names} was built "
                     "from, and the check used the old text: build the heap again (isabelle_build_heap), "
                     "or undo the change; then call again.")
    if roots:
        parts.append(f"{_some(roots)} changed after the session started: call again, or "
                     "isabelle_close(file_path, destroy=true) and isabelle_open.")
    return " ".join(parts)


def decide(rep: Dict[str, Any], facts: Dict[str, Any], heap: Dict[str, Any], path: str,
           whole: bool = True) -> Tuple[str, Optional[str]]:
    """(state, why and what helps). `facts`: Proof_Facts.report, or {"error": why there are none}.
    `heap`: heap_changes.changes."""
    if not rep:
        return CHECKING, "There is no check of this file yet: call again."
    own = sum(1 for c in rep.get("commands") or [] if c.get("status") == "failed")
    imported = sum(e.get("errors_total") or 0 for e in rep.get("imports") or [])
    found = f"{own} failed command(s) in this file, {imported} in imported files"
    waiting = unfinished(rep, path)
    if waiting:
        so_far = f"Errors so far: {found}" if own or imported else "No errors so far"
        return CHECKING, (f"The check is not finished; it waits for {waiting}. {so_far}. This is not a "
                          "result: it goes on in the background, call again to continue.")
    stale = _outdated(facts, heap)
    not_ok = facts.get("not_ok") or []
    if own or imported or rep.get("error"):
        text = f"The check is finished: {found}." if own or imported else str(rep["error"])
        return ERRORS, f"{text} {stale}".strip()
    if facts.get("header") is False:
        return ERRORS, (f"The imports of {path} were not loaded: one of them is missing or has errors. Check "
                        "the imported files first, then call again.")
    if any(c["status"] in _OPEN for c in not_ok):  # the document went on after the report
        return CHECKING, (f"{_at(not_ok)} is being checked again, because a file changed or another open "
                          "file uses it: call again to continue.")
    if not_ok:
        return ERRORS, f"The check is finished: errors in {_at(not_ok)}. {stale}".strip()
    if stale:
        return OUTDATED, stale
    if rep.get("proof_open"):
        return INCOMPLETE, ("The text ends inside a proof that is not finished: finish the proof"
                            + (" and write the final `end`" if whole else "") + ", then call again.")
    if facts.get("error"):
        return UNKNOWN, (f"No error was found, but whether everything is proved is not known: "
                         f"{facts['error']}. Call again; if it stays, "
                         "isabelle_close(file_path, destroy=true) and isabelle_open.")
    if whole and not facts["ended"]:
        return INCOMPLETE, (f"No errors, but {path} has no final `end`, so the theory is not complete: "
                            "write it, then call again.")
    if facts["without_proof"]:
        return INCOMPLETE, (f"No errors, but a proof is missing: {_at(facts['without_proof'])}. Replace it "
                            "by a proof, then call again.")
    if facts["left_out"]:
        return INCOMPLETE, ("No errors, but proofs may have been left out: " + _some(
            [f"{x['file']}: {x['why']}" for x in facts["left_out"]])
                            + ". Remove the option or the condition from the header, then call again.")
    if not rep.get("success"):
        return ERRORS, "The check is finished without success; the messages say why."
    if heap.get("unknown"):
        return UNKNOWN, ("No error was found, but whether the heap has the present text of its files is "
                         f"not known: {heap['unknown']}. Build the heap again (isabelle_build_heap), "
                         "then call again.")
    unproved = facts.get("unproved")
    if unproved is None:
        return CHECKING, ("Every command is checked without error; the search for theorems without a proof "
                          "in the imports and the heap is not finished: call again to continue.")
    if unproved["total"]:
        return INCOMPLETE, (
            f"No errors, but {unproved['total']} theorem(s) in this file, its imports or its heap were made "
            f"without a proof (`sorry`, quick_and_dirty or skip_proofs): {_some(unproved['theorems'])}. "
            "Prove them where they are stated; when that is in a heap, build it again without these "
            "options (isabelle_build_heap); then call again.")
    return CLEAN, None


# ---------------------------------------------------------------- the facts of a session


def _facts(session: Any, budget_s: float) -> Dict[str, Any]:
    try:
        raw = session._call_backend(  # pylint: disable=protected-access
            lambda: session.backend.raw.proof_facts(int(budget_s * 1000)),
            timeout=budget_s + Timeouts.COMMAND_DEFAULT)
        return json.loads(raw) if raw else {"error": "the prover shows no theory"}
    except Exception as e:  # pylint: disable=broad-exception-caught  # not known: never clean
        logger.warning("proof facts not available: %s: %s", type(e).__name__, e)
        return {"error": (str(e).splitlines() or [type(e).__name__])[0][:300]}


def _changed_loaded(session: Any, files: Sequence[str]) -> List[str]:
    """Those of `files`, which commands read by themselves, that changed since the document began."""
    since = getattr(session, "document_since", 0.0)

    def changed(path: str) -> bool:
        try:
            st = os.stat(path)
        except OSError:
            return True
        return max(st.st_mtime, st.st_ctime) >= since
    return [f for f in files if changed(f)]


def _changed_text(checked: Checked) -> List[str]:
    """The file, when its text is not the one the client sent (a synced file: proof_facts.scala)."""
    if checked.path is None or checked.synced:
        return []
    try:
        with open(checked.path, encoding="utf-8") as f:
            same = digest(f.read()) == checked.text
    except (OSError, ValueError):
        same = False
    return [] if same else [checked.path]


def of_session(session: Any, budget_s: float = _FACTS_S) -> Dict[str, Any]:
    """The verdict on what `session` checked last, for the files as they are now: `state`,
    `state_detail`, `waits_for` (the unfinished files and commands) and `heap_changed`."""
    checked: Optional[Checked] = getattr(session, "checked", None)
    rep = (getattr(session, "last_chunk_report", None) or {}).get("report") or {}
    path = (checked.path if checked else None) or "the text"
    done = bool(rep) and not rep.get("timed_out") and checked is not None
    facts: Dict[str, Any] = {}
    if done and not rep.get("error"):
        facts = _facts(session, max(_FACTS_S, budget_s))
        facts["changed"] = sorted({*facts.get("changed", []), *_changed_text(checked),
                                   *_changed_loaded(session, facts.get("loaded", []))})
    heap = heap_changes.changes(getattr(session, "heap_baseline", None))
    state, detail = decide(rep, facts, heap, path, checked.whole if checked else True)
    return {"state": state, "state_detail": detail, "waits_for": unfinished(rep, path) if rep else None,
            "heap_changed": heap["changed"]}
