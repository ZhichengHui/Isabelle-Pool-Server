"""The state of an open file, as the server decided it (server: services/verdict.py). Every tool takes
it from here and none derives its own: `clean` is the only state that means proved."""
from __future__ import annotations

from typing import Any, Dict, Optional

CLEAN, ERRORS, CHECKING, UNKNOWN = "clean", "errors", "still checking", "unknown"
BRIEF_S = 1.0  # a check that only looks how far the prover is
_OPEN = ("running", "unprocessed")

# for the tools' descriptions
STATES = """`clean` is the only one that means
    proved: the file as it is on disk now, with everything it imports and its heap, was checked to
    its final `end` without an error, and nothing was left out or made without a proof (`sorry`,
    quick_and_dirty, skip_proofs). `errors`: checked, and there are errors, in this file or in an
    imported one; `incomplete`: no errors, but a proof or the final `end` is missing, here or in
    something below; `outdated`: a file or the heap changed, so the result is not about the present
    text; `still checking`: not finished, so there is no result yet, also when no message is listed;
    `unknown`: the server could not find out. `state_detail` says why and which call helps."""


def summary(checked: Dict[str, Any]) -> Dict[str, Any]:
    """`state`, `state_detail` and `success`, the first fields of an answer about the whole file.
    `checked`: the server's answer to a load, or a file's `verdict` (FileBinding)."""
    state = checked.get("state")
    detail = checked.get("state_detail")
    if state is None:
        state, detail = UNKNOWN, "The server gave no state for this check: call again."
    return {"state": state, **({"state_detail": detail} if detail else {}), "success": state == CLEAN}


def blocks_queries(binding: Any) -> Optional[str]:
    """What the last check did not finish, when a command of the file itself is among it: a query runs
    after all of them. With only a proof of an imported file left (checked in parallel), the query
    can run: None."""
    own = (binding.last_report or {}).get("commands") or []
    if own and not any(c.get("status") in _OPEN for c in own):
        return None
    return binding.verdict.get("waits_for")
