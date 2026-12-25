"""Which processes hold the memory (``memory_facts()["holders"]``).

The session rows of the memory facts list only provers that an open session runs on. When
the total is far above their sum the client must see what holds the rest: a prover without a
session (a fault of this server), a build of this server, the gateway JVM, or processes
outside this server that share its memory limit (its cgroup), for example a client's own
``isabelle build``. The last figure is a difference (used minus everything below this
server's process), so it also contains files in memory (tmpfs) and kernel memory.
"""
from __future__ import annotations

import os
from typing import Any, Dict, Iterable, List, Optional

from server.app.services.memory_monitor import pgrp_map, read_rss

_MB = 1024.0 * 1024.0
#: Processes below this size are only counted in the sums.
MIN_PROVER_BYTES = 50 * 1024 * 1024


def read_pss(pid: int) -> Optional[int]:
    """Proportional set size in bytes (pages shared by several processes, for example a heap
    image, are divided among them, so the figures of processes can be added); RSS when the
    kernel does not tell it."""
    try:
        with open(f"/proc/{pid}/smaps_rollup", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("Pss:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return read_rss(pid)


def memory_holders(sessions: Iterable[Any], gateway_pid: Optional[int], used_bytes: int,
                   server_pid: Optional[int] = None) -> Dict[str, Any]:
    """MB held by the provers of open sessions, by provers without one, by builds of this
    server, by the server itself (with the gateway JVM), and by everything else in the limit.
    ``sessions_without_known_prover`` counts open sessions whose process is not identified yet:
    with it above 0 a prover listed without a session may belong to one of them."""
    sessions = list(sessions)
    known = {int(s.ml_pid) for s in sessions if getattr(s, "ml_pid", None)}
    unknown = sum(1 for s in sessions if not getattr(s, "ml_pid", None))
    procs = pgrp_map()
    children: Dict[int, List[int]] = {}
    for pid, (ppid, _pgrp, _comm) in procs.items():
        children.setdefault(ppid, []).append(pid)
    held = {"session": 0, "build": 0, "server": 0}
    without: List[int] = []
    stack = [(int(server_pid or os.getpid()), "server", False)]
    seen = set()
    while stack:
        pid, kind, in_gateway = stack.pop()
        if pid in seen or pid not in procs:
            continue
        seen.add(pid)
        size = read_pss(pid) or 0
        in_gateway = in_gateway or pid == gateway_pid
        if pid in known:
            kind = "session"
        elif kind == "server" and procs[pid][2] == "poly":
            if in_gateway and size >= MIN_PROVER_BYTES:
                kind = "without"
            elif not in_gateway:
                kind = "build"
        elif kind == "server" and procs[pid][2] == "java" and gateway_pid and not in_gateway:
            kind = "build"
        if kind == "without":
            without.append(size)
        else:
            held[kind] += size
        # the children of a prover (ATPs, ML_statistics monitors) belong to it
        stack.extend((c, "server" if kind == "without" else kind, in_gateway)
                     for c in children.get(pid, []))
    inside = sum(held.values()) + sum(without)
    return {
        "session_provers_mb": round(held["session"] / _MB, 1),
        "provers_without_session_mb": [round(x / _MB, 1) for x in sorted(without, reverse=True)],
        "sessions_without_known_prover": unknown,
        "server_builds_mb": round(held["build"] / _MB, 1),
        "server_mb": round(held["server"] / _MB, 1),
        "outside_server_mb": round(max(0, used_bytes - inside) / _MB, 1),
    }
