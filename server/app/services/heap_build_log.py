"""What the log of an `isabelle build -v -o process_output_tail=0` says: the theory being worked on,
its end without the noise of the Java runtime, and why it failed."""
from __future__ import annotations

import re
from typing import List, Optional

# JVM warnings under a CPU limit (one per call of os::processor_id): they say nothing about the build
_NOISE = re.compile(r"Invalid processor id")
_THEORY = re.compile(r"^(\S+): theory (\S+)( \d+%)?")
_NOT_AN_ERROR = re.compile(r"^(Started at |Finished at |\d+:\d+:\d+ elapsed time|ISABELLE_|ML_|Session \S+/)")
ERROR_CHARS = 20000


def lines(text: str) -> List[str]:
    return [ln.rstrip() for ln in text.splitlines() if ln.strip() and not _NOISE.search(ln)]


def tail(text: str, n: int = 4000) -> str:
    """The end of the log: whole lines, at most `n` characters."""
    kept, size = [], 0
    for line in reversed(lines(text)):
        size += len(line) + 1
        if size > n and kept:
            break
        kept.append(line[-n:])
    return "\n".join(reversed(kept))


def theory(text: str) -> Optional[str]:
    """The theory the build started last (Isabelle reports starts, and percentages of long ones)."""
    for line in reversed(lines(text)):
        m = _THEORY.match(line)
        if m:
            return m.group(2) + (m.group(3) or "")
    return None


def failure(text: str, returncode: Optional[int], log_path: str) -> str:
    """Every `***` line of a failed build from the first one on, and the return code. When there is
    none, the prover ended without an error message: then the end of the log."""
    every = lines(text)
    errors = [ln for ln in every if ln.startswith("***")]
    said = [ln for ln in errors if ln.strip("* ")]
    if said:
        body = _cut(errors, log_path)
    else:
        rest = [ln for ln in every if not _NOT_AN_ERROR.match(ln)]
        body = ("The build ended without an error message; the end of its log:\n"
                + "\n".join(ln[:500] for ln in rest[-15:]))
    return f"{body}\nisabelle build: return code {returncode}"


def _cut(errors: List[str], log_path: str) -> str:
    size = 0
    for i, line in enumerate(errors):
        size += len(line) + 1
        if size > ERROR_CHARS:
            return "\n".join(errors[:i] + [f"... {len(errors) - i} more error lines in {log_path}"])
    return "\n".join(errors)
