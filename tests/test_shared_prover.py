"""One prover per task group (ISABELLE_SHARED_PROVER_PER_GROUP), the parts without Isabelle:
routing of the backend factory call, the dependency key, the RSS totals, the close-time
kill of a prover that other sessions still use, and the MCP's scratch theory names.
The JVM side (repl_backend_gateway.scala "Groups", Session_Manager shared mode) is tested
live: tests/test_shared_prover_live.py, claude-work/2026-12-17-impl-shared-prover/."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest

from server.app.api.v1.routes.sessions import _session_inputs
from server.app.core.config import Server
from server.app.services import session_manager_helpers as helpers
from server.app.services.memory_policy import MemoryPolicyMixin
from server.app.services.memory_monitor import read_starttime
from server.app.services.session_memory import MemoryAwareSession
from server.app.services.threaded_backend import ThreadedBackend
from mcp_servers.lsp import scratch_names
from mcp_servers.lsp.config import Config as LspConfig

from tests.test_prover_reaping import FakeProver, _JavaLists, _manager, _NoopExitRaw


@pytest.fixture
def shared_on(monkeypatch):
    monkeypatch.setattr(Server, "SHARED_PROVER_PER_GROUP", True)


@pytest.fixture
def shared_off(monkeypatch):  # the default; explicit so the suite also runs with the env on
    monkeypatch.setattr(Server, "SHARED_PROVER_PER_GROUP", False)


# ------------------------------------------------------------ factory routing


class _RecordingGateway:
    def __init__(self):
        self.gateway = _JavaLists()
        self.calls = []

    def get_repl_backend_grouped(self, tag, group, *args):
        self.calls.append(("grouped", tag, group))
        return SimpleNamespace(exit=lambda: None)

    def get_repl_backend_tagged(self, tag, *args):
        self.calls.append(("tagged", tag))
        return SimpleNamespace(exit=lambda: None)

    def get_repl_backend_with_initial_theories(self, **kw):
        self.calls.append(("untagged",))
        return SimpleNamespace(exit=lambda: None)

    def close_backend(self, tag):
        return True

    def is_alive(self):
        return True


def test_shared_group_is_none_when_off(shared_off):
    assert helpers.shared_group("run-1") is None


def test_shared_group_when_on(shared_on):
    assert helpers.shared_group("run-1") == "run-1"
    assert helpers.shared_group(None) is None
    assert helpers.shared_group("") is None


def test_factory_call_off_uses_the_tagged_factory():
    gw = _RecordingGateway()
    helpers._factory_call(gw, ["T"], [], "HOL", tag="t1", group=None)
    helpers._factory_call(gw, ["T"], [], "HOL")
    assert gw.calls == [("tagged", "t1"), ("untagged",)]


def test_session_creation_off_is_tagged_not_grouped(shared_off):
    gw = _RecordingGateway()
    sm = _manager(gw)
    session = asyncio.run(sm._create_session(["Main"], "HOL", task_group="run-1"))
    assert gw.calls == [("tagged", str(session.session_id))]


def test_session_creation_on_joins_the_task_group(shared_on):
    gw = _RecordingGateway()
    sm = _manager(gw)
    s1 = asyncio.run(sm._create_session(["Main"], "HOL", task_group="run-1"))
    s2 = asyncio.run(sm._create_session(["Main"], "HOL", task_group="run-1"))
    s3 = asyncio.run(sm._create_session(["Main"], "HOL"))  # no group: a prover of its own
    assert (s1.shared_group, s2.shared_group, s3.shared_group) == ("run-1", "run-1", None)
    for s in (s1, s2, s3):
        s.close()
    assert gw.calls == [
        ("grouped", str(s1.session_id), "run-1"),
        ("grouped", str(s2.session_id), "run-1"),
        ("tagged", str(s3.session_id)),
    ]


# ------------------------------------------------------------ dependency key


def _request(**kw):
    base = dict(theories=["Main"], field="HOL", task_group="run-1", heap_session=None,
                project=None, session_dirs=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_dependency_key_unchanged_when_off(shared_off):
    assert _session_inputs(_request(), None)[4] is None


def test_dependency_key_names_the_group_when_on(shared_on):
    assert _session_inputs(_request(), None)[4] == "group:run-1"
    assert _session_inputs(_request(task_group="run-2"), None)[4] == "group:run-2"


# ------------------------------------------------------------ RSS totals


def _s(pid, rss, leased):
    return SimpleNamespace(ml_pid=pid, rss_bytes=rss, leased=leased)


def test_rss_totals_count_a_shared_prover_once():
    mb = 1024 * 1024
    sessions = [_s(10, 4000 * mb, True), _s(10, 4000 * mb, False), _s(10, 4000 * mb, True),
                _s(11, 1000 * mb, False), _s(None, 0, False)]
    totals = MemoryPolicyMixin.rss_totals(sessions)
    assert totals["sessions_rss_mb"] == 5000.0
    assert totals["sessions_rss_leased_mb"] == 4000.0
    assert totals["sessions_rss_unleased_mb"] == 1000.0


def test_rss_totals_distinct_provers_unchanged():
    mb = 1024 * 1024
    sessions = [_s(10, 100 * mb, True), _s(11, 200 * mb, False), _s(None, 50 * mb, True)]
    totals = MemoryPolicyMixin.rss_totals(sessions)
    assert totals == {"sessions_rss_mb": 350.0, "sessions_rss_leased_mb": 150.0,
                      "sessions_rss_unleased_mb": 200.0}


# ------------------------------------------------------------ close-time kill


@pytest.fixture
def prover():
    fake = FakeProver()
    yield fake
    fake.cleanup()


def _memory_session(shared_group=None) -> MemoryAwareSession:
    return MemoryAwareSession(
        session_id=uuid.uuid4(), session_theories=[], loaded_theories=["x"],
        dependency_key="k", wrapper_theory=None, session_field="HOL",
        backend=ThreadedBackend(_NoopExitRaw(), name="test-shared"), task_group="run",
        shared_group=shared_group,
    )


def _on(session, prover):
    session.ml_pid = prover.poly
    session.ml_starttime = read_starttime(prover.poly)


def test_close_spares_a_prover_another_open_session_runs_on(prover):
    a, b = _memory_session(), _memory_session()
    _on(a, prover)
    _on(b, prover)
    a.close()
    assert prover.running() == prover.tree  # b still uses it
    b.close()  # the last one: the JVM left it running, so it is ended from here
    assert prover.wait_gone() == []


def test_close_spares_the_group_prover_when_peers_pid_unknown(prover):
    group = f"run-{uuid.uuid4().hex[:6]}"
    a, b = _memory_session(group), _memory_session(group)
    _on(a, prover)  # b's pid is not known (reset just now)
    a.close()
    assert prover.running() == prover.tree
    b.close()


def test_close_spares_the_group_prover_of_a_creation_in_flight(prover):
    group, tag = f"run-{uuid.uuid4().hex[:6]}", str(uuid.uuid4())
    a = _memory_session(group)
    _on(a, prover)
    sm = _manager(_RecordingGateway())
    sm.begin_backend_create(tag, group)  # the JVM may have given it a's prover already
    a.close()
    assert prover.running() == prover.tree
    sm.end_backend_create(tag)
    b = _memory_session(group)
    _on(b, prover)
    b.close()  # nobody is left
    assert prover.wait_gone() == []


def test_close_without_shared_group_ignores_the_task_group(prover):
    a, b = _memory_session(), _memory_session()  # same task group, not shared
    _on(a, prover)
    a.close()
    assert prover.wait_gone() == []
    b.close()


# ------------------------------------------------------------ MCP scratch names


HEADER = '(* theory Foo imports Bar *)\ntheory "Foo" imports Main\nbegin\nlemma x: True by simp\n'


def test_scratch_names_off_leave_texts_alone(monkeypatch):
    monkeypatch.setattr(LspConfig, "SHARED_PROVER", False)
    assert scratch_names.scratch_name("Scratch", "abcd-1234-ef") == "Scratch"
    assert scratch_names.rename_header(HEADER, "abcd-1234-ef") == HEADER


def test_scratch_names_on_are_unique_per_session(monkeypatch):
    monkeypatch.setattr(LspConfig, "SHARED_PROVER", True)
    sid = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
    assert scratch_names.scratch_name("Scratch", sid) == "Scratch_s0f1e2d3c"
    out = scratch_names.rename_header(HEADER, sid)
    # the comment is not a header (no `imports` right after the name): untouched
    assert out.startswith("(* theory Foo imports Bar *)\n")
    assert 'theory "Foo_s0f1e2d3c" imports Main\nbegin' in out
    plain = scratch_names.rename_header("theory T1\n  imports Main\nbegin\n", sid)
    assert plain.startswith("theory T1_s0f1e2d3c\n  imports Main")
