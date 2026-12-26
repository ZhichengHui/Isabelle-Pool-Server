"""MULTI_FILE mode: an open file and the files it imports are one document, read from disk.

The Python side without a prover: the session asks the backend to sync the FILE (never a text
diff) and passes its report on; the MCP asks the server on every check, says which imported file
is not clean, and starts a new session only when the header needs another image."""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import uuid

import pytest

from mcp_servers.lsp import multi_file
from mcp_servers.lsp.config import Config
from mcp_servers.lsp.pool import FileBinding, LspPool
from mcp_servers.lsp.server import _attach_imported_files
from server.app.errors import SessionError
from server.app.services.session import _Isabelle_Session

TEXT = "theory A imports B begin\nlemma True by simp\nend"
BAD_IMPORT = {"file": "/p/B.thy", "status": "failed", "errors_total": 1, "commands_left": 0,
              "errors": [{"line": 7, "kind": "by", "id": 5, "text": "Failed"}],
              "running": [], "sorry_lines": []}


class _Raw:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def sync_file(self, path, budget_ms, probe_state):
        self.calls.append((path, budget_ms, probe_state))
        return json.dumps(self.reply)

    def reset(self):
        self.calls.append("reset")


class _Backend:
    def __init__(self, raw):
        self.raw = raw

    def submit(self, fn):
        future: concurrent.futures.Future = concurrent.futures.Future()
        future.set_result(fn())
        return future


def _session(reply):
    raw = _Raw(reply)
    return _Isabelle_Session(uuid.uuid4(), [], "HOL", _Backend(raw)), raw


def _report(success, imports=()):
    return {"timed_out": False, "success": success, "proof_open": False, "commands": [],
            "imports": list(imports), "imports_total": 1}


def test_the_backend_syncs_the_file_and_the_import_error_makes_the_check_fail():
    session, raw = _session(_report(False, [BAD_IMPORT]))
    out = session.load_document(TEXT, report=True, master_dir="/p", file_path="/p/A.thy", timeout=30, from_disk=True)
    assert out.success is False
    assert [c for c in raw.calls if c != "reset"] == [("/p/A.thy", 30000, False)]
    assert session.last_chunk_report["report"]["imports"][0]["file"] == "/p/B.thy"


def test_a_file_synced_from_disk_is_synced_again_without_a_reset():
    session, raw = _session(_report(True))
    session.load_document(TEXT, report=True, master_dir="/p", file_path="/p/A.thy", timeout=30, from_disk=True)
    raw.calls.clear()
    out = session.load_document(TEXT, report=True, master_dir="/p", file_path="/p/A.thy", timeout=30)
    assert out.success is True and raw.calls == [("/p/A.thy", 30000, False)]


def test_a_text_load_is_not_read_from_disk():
    session, _ = _session(_report(True))
    assert session._file_to_sync(None, True, "/p/A.thy", False) is None
    assert session._file_to_sync(["Main"], True, "/p/A.thy", True) is None
    with pytest.raises(SessionError, match="file_path"):  # never the text itself without a word
        session._file_to_sync(None, True, None, True)


@pytest.mark.parametrize("from_disk", [True, False])
def test_a_header_that_names_another_theory_is_an_error_and_no_other_file_is_read(from_disk):
    """/p/B.thy says `theory A`: /p/A.thy was checked, and its result shown for B.thy."""
    session, raw = _session(_report(True))
    out = session.load_document(TEXT, report=True, master_dir="/p", file_path="/p/B.thy", timeout=30,
                                from_disk=from_disk)
    assert out.success is False and "/p/B.thy" in out.error and "theory A" in out.error
    assert not [c for c in raw.calls if c != "reset"]
    assert session.last_chunk_report["report"]["error"] == out.error


def test_imported_files_are_shown_with_their_errors_and_unfinished_ones_are_noted():
    result = {}
    _attach_imported_files(result, [BAD_IMPORT])
    assert result["imported_files"] == [
        {"file": "/p/B.thy", "status": "failed", "errors_total": 1,
         "errors": [{"line": 7, "kind": "by", "text": "Failed"}]}]
    assert "imported_files_note" not in result
    _attach_imported_files(result, [{"file": "/p/C.thy", "status": "running", "commands_left": 3,
                                     "running": [{"line": 9, "kind": "apply", "running_for_s": 0.4},
                                                 {"line": 12, "kind": "by"}]}])
    assert result["imported_files"][0]["running"] == [
        {"line": 9, "kind": "apply", "running_for_s": 0.4},
        {"line": 12, "kind": "by", "running_for_s": None}]  # start not known
    assert "running_for_s is the time since the command itself" in result["imported_files_note"]
    assert "still being checked" in result["imported_files_note"]


class _Client:
    def __init__(self):
        self.loads = []

    async def load_document(self, session_id, text, **kwargs):
        self.loads.append((session_id, kwargs.get("from_disk")))
        return {"report": _report(True), "step_time_limit_s": 30}


def _pool(monkeypatch, context):
    monkeypatch.setattr(Config, "MULTI_FILE", True)
    pool, client, created = LspPool(), _Client(), []

    async def get_client():
        return client

    async def file_context(_client, _text, _path, _heap, _group, _notes):
        return [], context[0], list(context[1])

    async def create(path, group, heap, _old, release_old=True):
        created.append(path)
        return FileBinding(path, "new", "l2", group, context=(context[0], tuple(context[1])))

    async def destroy(_binding):
        created.append("destroyed")

    monkeypatch.setattr(pool, "client", get_client)
    monkeypatch.setattr(pool, "_create_binding", create)
    monkeypatch.setattr(pool, "_safe_destroy", destroy)
    monkeypatch.setattr(multi_file, "file_context", file_context)
    return pool, client, created


def test_an_unchanged_file_is_checked_again_because_an_import_may_have_changed(tmp_path, monkeypatch):
    pool, client, created = _pool(monkeypatch, ("HOL", ()))
    f = tmp_path / "A.thy"
    f.write_text(TEXT)
    b = FileBinding(str(f), "s", "l", "g", context=("HOL", ()))
    assert asyncio.run(pool.sync(b)) is True
    assert asyncio.run(pool.sync(b)) is False
    assert client.loads == [("s", True), ("s", True)] and created == []


def test_a_new_import_keeps_the_session_unless_it_needs_another_image(tmp_path, monkeypatch):
    context = ["HOL", ()]
    pool, client, created = _pool(monkeypatch, context)
    f = tmp_path / "A.thy"
    f.write_text(TEXT)
    b = FileBinding(str(f), "s", "l", "g", context=("HOL", ()))
    asyncio.run(pool.sync(b))
    f.write_text(TEXT.replace("imports B", "imports B C"))
    asyncio.run(pool.sync(b))
    assert b.session_id == "s" and created == []
    context[0] = "HOL-Library"
    f.write_text(TEXT.replace("imports B", 'imports B "HOL-Library.Multiset"'))
    asyncio.run(pool.sync(b))
    assert b.session_id == "new" and created == [str(f), "destroyed"]
    assert client.loads[-1] == ("new", True)


def test_the_reason_of_a_stopped_command_reaches_every_session_that_has_the_file(monkeypatch):
    from types import SimpleNamespace

    from server.app.services import memory_guard

    monkeypatch.setattr(memory_guard, "_CANCELLED", {})
    memory_guard._remember(SimpleNamespace(), [{"id": -7, "line": 8}], "step_timeout")
    other = SimpleNamespace()
    report = {"commands": [{"id": -7, "line": 8, "status": "failed", "canceled": True, "messages": []}],
              "imports": [{"file": "/p/B.thy", "errors": [{"id": -7, "line": 8, "text": ""},
                                                          {"id": -8, "line": 9, "text": "Failed"}]}]}
    assert memory_guard.annotate_report(other, report, 0.0) == "step_timeout"
    assert "step time limit" in report["commands"][0]["messages"][0]["text"]
    texts = [e["text"] for e in report["imports"][0]["errors"]]
    assert "step time limit" in texts[0] and texts[1] == "Failed"
