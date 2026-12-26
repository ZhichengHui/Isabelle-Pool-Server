"""What the log of an `isabelle build -v -o process_output_tail=0` says: the theory being worked on,
its end without the noise of the Java runtime, and why it failed."""
from __future__ import annotations

import re
from typing import Dict, List, Optional

# JVM warnings under a CPU limit (one per call of os::processor_id): they say nothing about the build
_NOISE = re.compile(r"Invalid processor id")
# every 2 s for each command that takes long
_RUNNING = re.compile(r"^(\S+: command .*) running for ([\d.]+)s (\(line .*\))$")
_THEORY = re.compile(r"^(\S+): theory (\S+)( \d+%)?")
_NOT_AN_ERROR = re.compile(r"^(Started at |Finished at |\d+:\d+:\d+ elapsed time|ISABELLE_|ML_|Session \S+/)")
ERROR_CHARS = 20000


def lines(text: str) -> List[str]:
    """The lines without noise; of the reports on one long command only the latest."""
    kept: Dict[object, str] = {}
    for i, line in enumerate(text.splitlines()):
        if line.strip() and not _NOISE.search(line):
            m = _RUNNING.match(line)
            key = m.group(1, 3) if m else i
            kept.pop(key, None)
            kept[key] = line.rstrip()
    return list(kept.values())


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
    """The unfinished theory the build reported last. Isabelle reports the start of each theory and
    percentages of long ones, but not the end of a short one."""
    open_theories: Dict[str, str] = {}
    for line in lines(text):
        m = _THEORY.match(line)
        if m:
            open_theories.pop(m.group(2), None)
            if m.group(3) != " 100%":
                open_theories[m.group(2)] = m.group(2) + (m.group(3) or "")
    return list(open_theories.values())[-1] if open_theories else None


def running(text: str) -> Optional[str]:
    """The command reported last as taking long, if nothing else was reported since."""
    last = (lines(text) or [""])[-1]
    return last.partition(": ")[2] if _RUNNING.match(last) else None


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
    killed = " (a process was killed, often for want of memory)" if returncode == 137 else ""
    return f"{body}\nisabelle build: return code {returncode}{killed}"


def _cut(errors: List[str], log_path: str) -> str:
    size = 0
    for i, line in enumerate(errors):
        size += len(line) + 1
        if size > ERROR_CHARS:
            return "\n".join(errors[:i] + [f"... {len(errors) - i} more error lines in {log_path}"])
    return "\n".join(errors)
