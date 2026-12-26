"""What an agent reads when something fails or is not finished (faults P1, P2, P4, P5, P8 of the
2026-12 agent runs)."""
import asyncio
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from mcp_servers.lsp import app as lsp, check_state, server
from mcp_servers.lsp.config import Config
from mcp_servers.lsp.idle_release import release_once
from mcp_servers.lsp.pool import FileBinding, LspPool, canonical_path
from mcp_servers.lsp.sibling_imports import sibling_imports
from server.app.errors import prover_message
from server.app.services import heap_advice, image_select, verdict
from tests.test_image_select import heaps  # noqa: F401  (fixture: images Lib, Big on HOL)

# ------------------------------------------------------------------ P1: the prover's own text

PY4J = """An error occurred while calling z:repl.ReplBackendGateway.get_repl_backend_grouped.
: java.lang.RuntimeException: Session start failed for session='H': *** Undefined session(s): "H"
*** The error(s) above occurred in session "H" (line 3 of "/w/p/ROOT")
\tat isabelle.Library$ERROR$.apply(library.scala:29)
\tat java.base/java.lang.Thread.run(Thread.java:1583)
Caused by: isabelle.Exn$User_Error: x
\t... 12 more
"""


class _Heaps:
    """The heap pool's listing: heap H belongs to group `other`."""

    def __init__(self, *entries):
        self.entries = entries or (("other", "H", "/w/p"),)

    def list(self, group=None):
        return [{"task_group": g, "session_name": n, "root_dir": d, "project": d, "built_at": i + 1.0}
                for i, (g, n, d) in enumerate(self.entries) if group in (None, g)]


def test_prover_message_keeps_the_error_lines_without_the_stack_trace():
    assert prover_message(RuntimeError(PY4J)) == (
        "Session start failed for session='H': *** Undefined session(s): \"H\"\n"
        '*** The error(s) above occurred in session "H" (line 3 of "/w/p/ROOT")')
    # an Isabelle error (ERROR): Py4J puts its text on a line of its own after ": "
    assert prover_message(RuntimeError("An error occurred while calling z:a.b.\n: \n*** No such file: \"/w/T.thy\"\n"
                                       "\tat isabelle.Exn$ERROR$.apply(exn.scala:27)\n")) == '*** No such file: "/w/T.thy"'
    assert prover_message(ValueError()) == "ValueError"


def test_an_unknown_session_names_the_group_that_has_it():
    hint = heap_advice.undefined_session_hint(PY4J, _Heaps(), "mine")
    assert "task_group='other', heap_session='H'" in hint
    assert heap_advice.undefined_session_hint(PY4J, _Heaps(("mine", "H", "/w/p")), "mine") == ""
    assert heap_advice.undefined_session_hint("*** other", _Heaps(), "mine") == ""


def test_an_exception_without_a_handler_is_answered_with_its_text(monkeypatch):
    from server.app.api.v1.routes import images
    from server.app.main import app

    async def fails(*_a, **_k):
        raise KeyError("root_dir")

    app.state.heap_pool = _Heaps()
    monkeypatch.setattr(images.asyncio, "to_thread", fails)
    # raise_server_exceptions: an exception that leaves the app closes the connection
    r = TestClient(app).post("/api/v1/select_field", json={"imports": [], "field": "HOL"})
    assert r.status_code == 500 and "KeyError: 'root_dir'" in r.json()["detail"]
    assert r.headers["X-Request-ID"] in r.json()["detail"]


# ------------------------------------------------------------------ P1 b, P2 c: heaps


def test_a_heap_of_the_group_is_checked_with_its_directory(heaps, monkeypatch):  # noqa: F811
    asked = []
    monkeypatch.setattr(image_select, "current",
                        lambda name, imgs, dirs: asked.append((name, dirs)) or "/w/lib" in dirs)
    dirs = heap_advice.own_heap_dirs(_Heaps(("g", "Lib", "/w/old"), ("g", "Lib", "/w/lib")), "g")
    sel = image_select.selection(["Lib.A"], "HOL", (), dirs)
    assert sel["field"] == "Lib" and asked == [("Lib", ("/w/lib",))]


class _Building(_Heaps):
    def list(self, group=None):
        return [{**e, "built_at": None} for e in super().list(group)]


def test_a_heap_is_known_while_it_is_built():
    assert heap_advice.own_heap_dirs(_Building(("g", "H", "/w/p")), "g") == {"H": "/w/p"}
    assert "task_group='other', heap_session='H'" in heap_advice.undefined_session_hint(PY4J, _Building(), "mine")


def _note(imports, field="HOL", pool=None, dirs=(), heaps_known=None):
    sel = image_select.selection(imports, field, tuple(dirs), heaps_known)
    return heap_advice.source_note(sel, dirs, pool or _Heaps(), "g")


def test_loading_a_framework_from_source_is_announced_with_the_heap_to_use(heaps, tmp_path):  # noqa: F811
    assert _note(["Lib.A"]) is None and _note(["Main"]) is None
    several = _note(["Big.B", "New.C"])
    assert "Big.B, New.C" in several and "session NAME = Big +" in several and "New.C)" in several
    assert "No built heap contains them" in _note(["New.C"])
    (tmp_path / "ROOT").write_text("session New = HOL +\n  theories C\n")
    assert _note(["New.C"], dirs=[str(tmp_path)]) is None  # the project's own session
    heaps.update({"Lib", "Big"})
    assert "The heap Lib contains them but cannot be used" in _note(["Lib.A"])
    foreign = _note(["Lib.A"], pool=_Heaps(("other", "Lib", "/w/p")))
    assert "task_group='other', heap_session='Lib'" in foreign
    part = _note(["Lib.A", "New.C"], pool=_Heaps(("other", "Lib", "/w/p")))
    assert "Lib (task group other, built from /w/p) contains the most (not: New.C)" in part
    # opened on a heap of the group that lacks what another heap of the group has
    heaps.clear()
    sel = {"field": "HOL", "from_source": ["Lib.A"], "stale": [], "field_stale": False}
    own = heap_advice.source_note(sel, (), _Heaps(("other", "Lib", "/x"), ("g", "Lib", "/w/p")), "g")
    assert "task_group='g', heap_session='Lib'" in own


def test_the_heap_a_file_is_opened_on_is_checked_for_missing_imports(heaps):  # noqa: F811
    assert heap_advice.missing_in("Lib", ["Lib.A", "Big.B", "Main"]) == ["Big.B"]
    assert heap_advice.missing_in("NoImage", ["Lib.A"]) == []


class _Headers:
    async def parse_theory_header(self, text):
        return {"imports": text.split()}


@pytest.mark.parametrize("length", [2, 40, 1500])
def test_imports_are_followed_however_long_the_chain_is(tmp_path, length):
    for i in range(length):
        nxt = f"T{i + 1}" if i + 1 < length else "Framework.All T0"  # and back: a cycle
        (tmp_path / f"T{i}.thy").write_text(nxt)
    found = asyncio.run(sibling_imports(_Headers(), [str(tmp_path / "T0")], set()))
    assert found == ["Framework.All"]


# ------------------------------------------------------------------ P4, P5, P8: the MCP's answers


class _Server:
    last_memory_state = "ok"

    def __init__(self):
        self.report, self.checks, self.queries, self.acquired = {}, [], [], []

    async def parse_theory_header(self, _text):
        return {"imports": ["Main"], "suggested_field": None}

    async def select_image(self, imports, field, dirs, **kw):
        self.selected = kw
        return {"field": field, "note": "LOADS FROM SOURCE" if kw["heap_session"] == "Thin" else None}

    async def acquire_session(self, **kw):
        self.acquired.append(kw)
        n = len(self.acquired)
        return {"session_id": f"s{n}", "lease_id": f"l{n}", "reused": False}

    async def heap_changes(self, *_a, **_k):
        return {"changed": []}

    async def load_document(self, _sid, _text, *, timeout, **_k):
        self.checks.append(timeout)
        from tests.test_mcp_lsp_server import server_verdict
        return {"report": self.report, "step_time_limit_s": 30, **server_verdict(self.report, path=self.file)}

    async def diagnostic(self, _sid, command, timeout=None, **_k):
        self.queries.append((command, timeout))
        return {"success": True, "output": "ok"}

    async def attempt(self, *_a, **_k):
        return {"candidates": [{"candidate": "x", "report": {"success": True, "commands": []}}]}

    async def release_session(self, *_a, **_k):
        return {}


@pytest.fixture
def ips(monkeypatch, tmp_path):
    from mcp_servers.lsp import attempt_tools

    srv, pool = _Server(), LspPool()

    async def client():
        return srv

    monkeypatch.setattr(pool, "client", client)
    for module in (lsp, server, attempt_tools):
        monkeypatch.setattr(module, "pool", pool)
    monkeypatch.setattr(Config, "MULTI_FILE", True)
    monkeypatch.setattr(Config, "PROJECT_SESSIONS", False)
    f = tmp_path / "A.thy"
    f.write_text("theory A imports Main begin\nend\n")
    srv.file, srv.pool = str(f), pool
    return srv


def _call(tool, *args, **kwargs):
    out = asyncio.run(tool(*args, **kwargs))
    return out, json.loads(out)


OK = {"success": True, "timed_out": False, "commands": [{"line": 1, "kind": "theory", "status": "ok"}]}
IMPORT_RUNS = {
    "success": False, "timed_out": True, "commands": [{"line": 1, "kind": "theory", "status": "unprocessed"}],
    "imports": [{"file": "/p/B.thy", "status": "running", "commands_left": 7,
                 "running": [{"line": 12, "kind": "by"}]}]}
FAILED = {"success": False, "timed_out": False, "commands": [
    {"line": 2, "kind": "by", "status": "failed", "messages": [{"sev": "error", "text": "no"}]},
    {"line": 5, "kind": "by", "status": "failed", "messages": [{"sev": "error", "text": "neither"}]}]}


def test_the_answer_begins_with_its_state(ips):
    ips.report = OK
    text, out = _call(lsp.isabelle_diagnostic_messages, ips.file)
    assert out["state"] == "clean" and list(out)[0] == "state" and '"state"' in text[:20]
    ips.report = FAILED
    _, out = _call(lsp.isabelle_diagnostic_messages, ips.file)
    assert out["state"] == "errors" and [m["line"] for m in out["messages"]] == [2, 5]  # all errors
    ips.report = {**OK, "success": False, "imports": [{"file": "/p/B.thy", "status": "failed", "errors_total": 3}]}
    _, out = _call(lsp.isabelle_diagnostic_messages, ips.file)
    assert out["state"] == "errors" and "3 in imported files" in out["state_detail"]


def test_an_unfinished_check_says_what_it_waits_for(ips):
    ips.report = IMPORT_RUNS
    _, out = _call(lsp.isabelle_diagnostic_messages, ips.file)
    assert out["state"] == "still checking" and out["success"] is False and list(out)[0] == "state"
    detail = out["state_detail"]
    assert "/p/B.thy (running: line 12 `by`; 7 commands left)" in detail
    assert "No errors so far" in detail and "This is not a result" in detail
    ips.report = {**FAILED, "timed_out": True}
    _, out = _call(lsp.isabelle_diagnostic_messages, ips.file)
    assert out["state"] == "still checking" and "Errors so far: 2 failed" in out["state_detail"]


def test_a_file_whose_imports_are_still_loading_says_so(ips):
    ips.report = {"success": False, "timed_out": True, "commands": [], "error": "loading 207 theories from source: X.Y"}
    _, out = _call(lsp.isabelle_diagnostic_messages, ips.file)
    assert out["state"] == "still checking" and "loading 207 theories from source" in out["state_detail"]
    _, out = _call(lsp.isabelle_query, ips.file, "thm TrueI")
    assert out["error"] == "not_finished" and "loading 207 theories from source" in out["detail"]


def test_the_seconds_of_a_running_command_are_the_ones_of_the_server():
    entry = {**IMPORT_RUNS["imports"][0], "running": [{"line": 12, "kind": "by", "running_for_s": 95.2}]}
    b = FileBinding("/p/A.thy", "s", "l", "g", last_report={**IMPORT_RUNS, "imports": [entry]})
    assert "line 12 `by` for 95 s;" in verdict.unfinished(b.last_report, b.file_path)


def test_a_query_answers_at_once_while_something_is_unfinished(ips):
    ips.report = IMPORT_RUNS
    _call(lsp.isabelle_diagnostic_messages, ips.file)
    _, out = _call(lsp.isabelle_query, ips.file, "thm TrueI")
    assert out["error"] == "not_finished" and "/p/B.thy (running: line 12" in out["detail"]
    assert ips.queries == [] and ips.checks == [Config.LOAD_TIMEOUT, check_state.BRIEF_S]
    ips.report = OK  # finished meanwhile: the short look sees it, and the query runs
    _, out = _call(lsp.isabelle_query, ips.file, "thm TrueI")
    _call(lsp.isabelle_query, ips.file, "thm TrueI", timeout_s=5)
    _call(lsp.isabelle_query, ips.file, "thm TrueI", timeout_s=9999)
    assert out["success"] and [t for _, t in ips.queries] == [60, 5, lsp.QUERY_MAX_S]


def test_a_query_runs_while_only_a_proof_of_an_import_is_left(ips):
    ips.report = {**IMPORT_RUNS, "commands": OK["commands"]}  # the file itself is finished
    _, out = _call(lsp.isabelle_query, ips.file, "thm TrueI")
    assert out["success"] and ips.queries == [("thm TrueI", 60)]


def test_multi_attempt_does_not_open_a_file(ips):
    from mcp_servers.lsp.attempt_tools import isabelle_multi_attempt

    ips.report = OK
    _, out = _call(isabelle_multi_attempt, ips.file, 2, ["x"])
    assert out["error"] == "not_open" and "isabelle_open" in out["detail"] and ips.acquired == []
    _call(lsp.isabelle_open, ips.file, "g", "H")
    _, out = _call(isabelle_multi_attempt, ips.file, 2, ["x"])
    assert out[0]["verdict"] == "ok" and len(ips.acquired) == 1
    # released while idle: reopened, on the same heap
    asyncio.run(release_once(ips.pool, 0.0, now=time.time() + 9999))
    assert ips.pool._bindings == {}
    _, out = _call(isabelle_multi_attempt, ips.file, 2, ["x"])
    assert out[0]["verdict"] == "ok"
    assert [(a["task_group"], a["heap_session"]) for a in ips.acquired] == [("g", "H")] * 2
    # closed by the agent: not open any more
    _call(lsp.isabelle_close, ips.file)
    assert _call(isabelle_multi_attempt, ips.file, 2, ["x"])[1]["error"] == "not_open"


def test_the_first_answer_warns_about_loading_from_source(ips):
    ips.report = OK
    _, out = _call(lsp.isabelle_open, ips.file, "g", "Thin")
    assert out["heap_note"] == "LOADS FROM SOURCE" and ips.selected == {
        "task_group": "g", "heap_session": "Thin"}
    assert ips.acquired[0]["theories"] == []  # MULTI_FILE: the header brings the imports, nothing else


def test_a_file_that_is_still_opening_carries_the_warning_too(ips, monkeypatch):
    from mcp_servers.lsp import opening

    async def hangs(**_k):
        await asyncio.sleep(3600)

    monkeypatch.setattr(ips, "acquire_session", hangs)
    monkeypatch.setattr(opening, "limit", lambda: 0.2)
    _, out = _call(lsp.isabelle_open, ips.file, "g", "Thin")
    assert out["error"] == "still_opening" and list(out)[0] == "state"
    assert out["state"] == "still checking" and out["heap_note"] == "LOADS FROM SOURCE"
    assert canonical_path(ips.file) == os.path.realpath(ips.file)
