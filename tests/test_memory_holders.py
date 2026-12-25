"""Which processes hold the memory (server/app/services/memory_holders.py), on a fake
process table: provers of open sessions, provers without one, builds, the server, the rest."""

from __future__ import annotations

from types import SimpleNamespace

from server.app.services import memory_holders as mh
from server.app.services.memory_policy import _holders_text

MB = 1024 * 1024

# pid: (parent, command, MB). 10 = server, 20 = gateway launcher, 21 = gateway JVM
TABLE = {
    1: (0, "bwrap", 1), 10: (1, "python", 200), 20: (10, "bash", 2), 21: (20, "java", 3000),
    30: (21, "bash_process", 1), 31: (30, "poly", 6700), 32: (31, "poly", 30),  # open session
    40: (21, "bash_process", 1), 41: (40, "poly", 5000), 42: (41, "poly", 30),  # nobody's
    50: (10, "bash", 1), 51: (50, "java", 400), 52: (51, "poly", 2500),  # a build of the server
    60: (1, "python", 100),  # not below the server
}


def _holders(monkeypatch, sessions, used_mb):
    monkeypatch.setattr(mh, "pgrp_map", lambda: {p: (pp, p, c) for p, (pp, c, _) in TABLE.items()})
    monkeypatch.setattr(mh, "read_pss", lambda pid: TABLE[pid][2] * MB)
    return mh.memory_holders(sessions, 20, used_mb * MB, server_pid=10)


def test_every_kind_of_holder(monkeypatch):
    h = _holders(monkeypatch, [SimpleNamespace(ml_pid=31), SimpleNamespace(ml_pid=31)], 30000)
    assert h["session_provers_mb"] == 6730  # with its monitor, once for two sessions
    assert h["provers_without_session_mb"] == [5000]
    assert h["sessions_without_known_prover"] == 0
    assert h["server_builds_mb"] == 2900
    known = 6730 + 5000 + 2900 + h["server_mb"]
    assert 3200 <= h["server_mb"] <= 3300
    assert h["outside_server_mb"] == 30000 - known
    text = _holders_text({"holders": h})
    assert "1 prover(s) without an open session 5000MB" in text


def test_a_session_whose_prover_is_not_known_yet_is_counted(monkeypatch):
    h = _holders(monkeypatch, [SimpleNamespace(ml_pid=31), SimpleNamespace(ml_pid=None)], 100)
    assert h["sessions_without_known_prover"] == 1
    assert h["outside_server_mb"] == 0  # never negative
