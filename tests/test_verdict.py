"""`clean` is said by one function (services/verdict.py), and only when everything it stands for is known."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from mcp_servers.lsp import check_state
from server.app.services import heap_changes, heap_freshness, heap_hint, session_manager, verdict
from server.app.services.session import SessionStatus
from server.app.services.verdict import decide

P = "/p/A.thy"
REP = {"success": True, "timed_out": False, "proof_open": False, "error": None,
       "commands": [{"line": 4, "kind": "by", "status": "ok"}], "imports": []}
FACTS = {"commands": 5, "header": True, "not_ok": [], "ended": True, "without_proof": [], "left_out": [], "changed": [],
         "unproved": {"total": 0, "theorems": []}}
HEAP = {"changed": [], "rebuilt": False, "unknown": ""}
AT = {"file": P, "line": 4, "kind": "sorry"}
FAILED = {"line": 4, "kind": "by", "status": "failed"}


def test_clean_needs_every_fact():
    assert decide(REP, FACTS, HEAP, P) == ("clean", None)
    assert decide(REP, {**FACTS, "ended": False}, HEAP, "the text", whole=False) == ("clean", None)


@pytest.mark.parametrize("rep, facts, heap, state, words", [
    ({"commands": [FAILED], "success": False}, {}, {}, "errors", "1 failed command(s) in this file"),
    ({"imports": [{"file": "/p/B.thy", "errors_total": 2}]}, {}, {}, "errors", "2 in imported files"),
    ({"error": "Cannot load theory"}, {}, {}, "errors", "Cannot load theory"),
    ({"success": False}, {}, {}, "errors", "without success"),
    ({}, {"header": False}, {}, "errors", "imports of /p/A.thy were not loaded"),
    ({"timed_out": True, "commands": [{"line": 4, "kind": "by", "status": "running", "running_for_s": 9}]},
     {}, {}, "still checking", "line 4 `by` for 9 s"),
    ({}, {"not_ok": [{**AT, "status": "running"}]}, {}, "still checking", "being checked again"),
    ({}, {"not_ok": [{**AT, "status": "failed"}]}, {}, "errors", "A.thy line 4"),
    ({}, {"unproved": None}, {}, "still checking", "not finished"),
    ({"proof_open": True}, {}, {}, "incomplete", "inside a proof"),
    ({}, {"ended": False}, {}, "incomplete", "final `end`"),
    ({}, {"without_proof": [AT]}, {}, "incomplete", "line 4 `sorry`"),
    ({}, {"left_out": [{"file": P, "why": "option skip_proofs"}]}, {}, "incomplete", "skip_proofs"),
    ({}, {"unproved": {"total": 5, "theorems": ["L.a", "L.b", "L.c", "L.d"]}}, {}, "incomplete", "L.a, L.b, L.c"),
    ({}, {"changed": ["/p/B.thy"]}, {}, "outdated", "/p/B.thy changed on disk"),
    ({}, {}, {"changed": [{"file": "/l/L.thy", "session": "Low"}]}, "outdated", "isabelle_build_heap"),
    ({}, {}, {"changed": [{"file": "/p/ROOT", "session": heap_changes.ROOTS}]}, "outdated", "isabelle_open"),
    ({}, {}, {"unknown": "the build database of L is missing"}, "unknown", "database of L"),
    ({}, {"error": "the prover shows no theory"}, {}, "unknown", "shows no theory"),
])
def test_every_other_state_says_why(rep, facts, heap, state, words):
    said, why = decide({**REP, **rep}, {**FACTS, **facts}, {**HEAP, **heap}, P)
    assert said == state and words in why


def test_errors_on_an_old_text_name_the_change_too():
    state, why = decide({**REP, "commands": [FAILED]}, {**FACTS, "changed": ["/p/B.thy"]}, HEAP, P)
    assert state == "errors" and "/p/B.thy changed" in why


def test_no_report_is_not_a_result():
    assert decide({}, {}, HEAP, P)[0] == "still checking"


def _session(text, synced=False, facts=None, path=P, baseline=None):
    raw = SimpleNamespace(proof_facts=lambda _ms: "" if facts is None else json.dumps(facts))
    return SimpleNamespace(backend=SimpleNamespace(raw=raw), _call_backend=lambda f, timeout: f(),
                           checked=verdict.Checked(path, verdict.digest(text), synced, True),
                           last_chunk_report={"report": REP}, heap_baseline=baseline)


KNOWN = heap_changes.Baseline("HOL", {})


def test_a_text_that_is_not_on_disk_any_more_is_not_clean(tmp_path):
    f = tmp_path / "A.thy"
    f.write_text("one")
    s = _session("one", facts=FACTS, path=str(f), baseline=KNOWN)
    assert verdict.of_session(s)["state"] == "clean"
    f.write_text("two")
    assert verdict.of_session(s)["state"] == "outdated"
    f.unlink()
    assert verdict.of_session(s)["state"] == "outdated"


def test_what_the_prover_or_the_heap_does_not_say_is_unknown():
    assert verdict.of_session(_session("t", synced=True, baseline=KNOWN))["state"] == "unknown"
    assert verdict.of_session(_session("t", synced=True, facts=FACTS))["state"] == "unknown"  # no record
    s = _session("t", synced=True, facts=FACTS, baseline=KNOWN)

    def broken(_f, timeout):
        raise RuntimeError("gateway gone")
    s._call_backend = broken
    out = verdict.of_session(s)
    assert out["state"] == "unknown" and "gateway gone" in out["state_detail"]


def test_a_tool_answers_success_only_for_clean():
    assert check_state.summary({"state": "clean"}) == {"state": "clean", "success": True}
    assert check_state.summary({"state": "incomplete", "state_detail": "x"})["success"] is False
    assert check_state.summary({})["state"] == "unknown"


# ------------------------------------------------------------ heaps


def test_a_root_file_of_the_session_directories_is_watched(tmp_path, monkeypatch):
    monkeypatch.setattr(heap_changes, "_sources", lambda field: ({}, []))
    (tmp_path / "ROOT").write_text("session A = HOL + theories T")
    heap_changes.record_start("t", "HOL", [str(tmp_path)])
    base = heap_changes.take_start("t")
    (tmp_path / "ROOT").write_text("(* note *) session A = HOL + theories T")
    assert heap_changes.changes(base)["changed"] == []
    (tmp_path / "ROOT").write_text("session A in two = HOL + theories T")
    assert heap_changes.changes(base) == {"rebuilt": True, "unknown": "", "changed": [
        {"file": str(tmp_path / "ROOT"), "session": heap_changes.ROOTS}]}


def test_a_heap_whose_record_fails_is_unknown(monkeypatch):
    def broken(_field):
        raise OSError("disk")
    monkeypatch.setattr(heap_changes, "_sources", broken)
    heap_changes.record_start("t", "HOL")
    assert "disk" in heap_changes.changes(heap_changes.take_start("t"))["unknown"]


def test_a_warm_session_on_an_old_heap_is_not_given_out(monkeypatch):
    def session(name):
        return SimpleNamespace(status=SessionStatus.ACTIVE, leased=False, dependency_key="k", name=name,
                               command_history=[], try_acquire_lease=lambda _l: True)
    from collections import OrderedDict
    mgr = session_manager.SessionManager.__new__(session_manager.SessionManager)
    mgr._lru = OrderedDict(good=session("good"), old=session("old"))
    monkeypatch.setattr(mgr, "build_dependency_key", lambda *a, **k: "k", raising=False)
    monkeypatch.setattr(session_manager, "outdated", lambda s: s.name == "old")
    assert mgr._find_and_lease_session_locked(lease_id="l").name == "good"


@pytest.mark.parametrize("body, option, found", [
    ('lemma "x" by simp (* sorry *)', "", ""), ('lemma "x" sorry', "", "A.thy has sorry"),
    ('lemma "x" \\<proof>', "", "\\<proof>"), ("text \\<open>no sorry here\\<close>", "", ""),
    ("", " options [quick_and_dirty]", "ROOT entry"), ("", " options [skip_proofs = false]", ""),
])
def test_the_answer_of_a_build_names_what_has_no_proof(tmp_path, body, option, found):
    f = tmp_path / "A.thy"
    f.write_text(f"theory A imports Main begin\n{body}\nend")
    said = heap_freshness.without_proof({"session_name": "H", "theory_files": [{"path": str(f)}],
                                         "root_text": f"session H = HOL +{option} theories A"})
    assert (found in said) if found else said == ""


def test_an_import_that_another_one_brings_is_left_out():
    """C1: `imports A Given` where A imports Given: the heap's name for Given may be refused."""
    listed = {"imports": ["/p/A.thy", "/t/Given.thy"], "files": [
        {"file": "/p/A.thy", "theory": "Draft.A", "imports": ["/t/Given.thy"]},
        {"file": "/t/Given.thy", "theory": "Draft.Given", "imports": []}]}
    names = {"/p/A.thy": "H.A", "/t/Given.thy": "H.Given"}
    said = heap_hint._imports_to_change(names, listed, "/p/X.thy")
    assert said == 'in /p/X.thy import "H.A" for A and leave out the import of Given (A imports it)'


def test_a_file_that_a_command_read_by_itself_is_watched_by_its_time(tmp_path):
    """A text sent by the client: the prover has no digest of its `ML_file`."""
    ml = tmp_path / "x.ML"
    ml.write_text("val x = 1;")
    s = _session("t", synced=True, facts={**FACTS, "loaded": [str(ml)]}, baseline=KNOWN)
    s.document_since = ml.stat().st_ctime + 1
    assert verdict.of_session(s)["state"] == "clean"
    s.document_since = ml.stat().st_ctime - 1
    assert verdict.of_session(s)["state"] == "outdated"
    s.document_since += 2
    ml.unlink()
    assert verdict.of_session(s)["state"] == "outdated"
