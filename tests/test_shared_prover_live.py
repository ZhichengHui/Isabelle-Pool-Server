"""Provers of a task group that nobody uses any more (ISABELLE_SHARED_PROVER_PER_GROUP).

A group has one prover per image. Closing the last session on an image must stop that image's
prover although other sessions of the group stay open; before, it lived (and held its memory)
until the group's last session closed, and a memory refusal could not name it.

Opt-in like test_gateway_heap_leak.py (own gateway JVM, never the pool server's; images Pure
and HOL):

    ISABELLE_LIVE_TESTS=1 ISABELLE_HOME=... pytest tests/test_shared_prover_live.py
"""

from __future__ import annotations

import os
import random
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

LIVE = os.environ.get("ISABELLE_LIVE_TESTS") == "1" and sys.platform.startswith("linux")
pytestmark = pytest.mark.skipif(
    not LIVE, reason="live test: set ISABELLE_LIVE_TESTS=1 and ISABELLE_HOME (HOL heap)"
)


class Group:
    """The backends of one task group on a gateway of the test's own."""

    def __init__(self, gw):
        from tests import gateway_leak_probe as probe

        self.gw, self.name = gw, f"g-{uuid.uuid4().hex[:8]}"
        self._descendants, self._comm = probe._descendants, probe._comm

    def open(self, field):
        tag, java = str(uuid.uuid4()), self.gw.gateway.jvm.java.util.ArrayList
        return self.gw.get_repl_backend_grouped(tag, self.name, False, 10, java(), field, java())

    def provers(self):
        """Pids of the running provers, without the poly that Isabelle starts beside each of
        them to read its statistics."""
        out = set()
        for pid in self._descendants(self.gw.process.pid):
            if self._comm(pid) == "poly":
                try:
                    cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
                except OSError:
                    continue
                if cmdline and b"ML_Statistics" not in cmdline:
                    out.add(pid)
        return out

    def wait_provers(self, n, seconds=20.0):
        end = time.time() + seconds
        while len(self.provers()) != n and time.time() < end:
            time.sleep(0.2)
        return self.provers()


@pytest.fixture(scope="module")
def gateway():
    from server.repl.src.python.repl_backend_gateway import ReplBackendGatewayProcess

    gw = ReplBackendGatewayProcess()
    yield gw
    gw.terminate()


@pytest.fixture
def group(gateway):
    g = Group(gateway)
    assert g.wait_provers(0) == set()
    return g


def test_last_session_of_an_image_stops_its_prover_only(group):
    hol = group.open("HOL")
    hol_prover = group.provers()
    pure1, pure2 = group.open("Pure"), group.open("Pure")
    both = group.provers()
    assert len(hol_prover) == 1 and len(both) == 2  # the two on Pure share one
    pure1.exit()
    time.sleep(1)
    assert group.provers() == both  # pure2 still works on it
    pure2.exit()
    assert group.provers() == hol_prover  # gone when exit() returns; the other image goes on
    assert hol.session_phase() == "Ready"
    hol.exit()
    assert group.wait_provers(0) == set()


def test_reset_keeps_the_prover(group):
    hol, pure = group.open("HOL"), group.open("Pure")
    before = group.provers()
    pure.reset()  # the only session on its image lets go of the prover and takes it again
    assert group.provers() == before
    hol.exit()
    pure.exit()
    assert group.wait_provers(0) == set()


def test_failed_creation_leaves_no_prover(group):
    hol = group.open("HOL")
    lst = group.gw.gateway.jvm.java.util.ArrayList()
    lst.add("/nonexistent/No_Such_Theory")
    with pytest.raises(Exception):
        group.gw.get_repl_backend_grouped(str(uuid.uuid4()), group.name, False, 10, lst, "Pure",
                                          group.gw.gateway.jvm.java.util.ArrayList())
    assert len(group.wait_provers(1)) == 1
    hol.exit()
    assert group.wait_provers(0) == set()


@pytest.mark.parametrize("other_open", [True, False])
def test_open_while_the_last_session_closes(group, other_open):
    """An open that meets the close of the image's last session gets a prover that lives."""
    rnd = random.Random(1)
    other = group.open("HOL") if other_open else None
    for _ in range(6):
        first, opened, failed = group.open("Pure"), [], []

        def late_open(delay):
            time.sleep(delay)
            try:
                opened.append(group.open("Pure"))
            except Exception as e:  # pylint: disable=broad-exception-caught
                failed.append(e)

        threads = [threading.Thread(target=late_open, args=(rnd.uniform(0, 0.3),)) for _ in range(2)]
        for t in threads:
            t.start()
        time.sleep(rnd.uniform(0, 0.3))
        first.exit()
        for t in threads:
            t.join()
        time.sleep(0.5)
        assert not failed
        assert [b.session_phase() for b in opened] == ["Ready", "Ready"]
        assert len(group.wait_provers(1 + other_open)) == 1 + other_open
        for b in opened:
            b.exit()
        assert len(group.wait_provers(int(other_open))) == int(other_open)
    if other is not None:
        other.exit()
    assert group.wait_provers(0) == set()
