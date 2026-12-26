"""An edit of a theory of the heap that a session runs on has no effect on the session: the server
finds such edits (heap_changes.py), and the MCP says so until the heap is rebuilt, then continues
on a new session (heap_state.py)."""
from __future__ import annotations

import asyncio
import hashlib
import sqlite3

import pytest

from mcp_servers.lsp import heap_state
from mcp_servers.lsp.pool import FileBinding, LspPool
from server.app.services import heap_changes, image_select


def _build(heaps, name, files, inputs=()):
    """The image and build database that `isabelle build -b` leaves."""
    (heaps / "log").mkdir(parents=True, exist_ok=True)
    (heaps / name).write_text("image")
    db = heaps / "log" / f"{name}.db"
    db.unlink(missing_ok=True)
    con = sqlite3.connect(db)
    con.execute("create table isabelle_session_info (sources, input_heaps)")
    sources = "\n".join(f"{hashlib.sha1(f.read_bytes()).hexdigest()} {f}" for f in files)
    con.execute("insert into isabelle_session_info values (?, ?)",
                (sources + "\nabc ~~/src/HOL/Main.thy\nabc <meta_info>", "\n".join(f"x {i}" for i in inputs)))
    con.commit()
    con.close()


@pytest.fixture
def project(tmp_path, monkeypatch):
    heaps = tmp_path / "heaps"
    a, b = tmp_path / "A.thy", tmp_path / "B.thy"
    a.write_text("a1")
    b.write_text("b1")
    _build(heaps, "Low", [a])
    _build(heaps, "Top", [b], ["Low"])
    monkeypatch.setattr(image_select, "images", lambda: {n: heaps / n for n in ("Low", "Top")})
    monkeypatch.setattr(image_select, "settings", dict)
    heap_changes.record_start("tag", "Top")
    return heaps, a, b, heap_changes.take_start("tag")


def test_an_edit_in_any_layer_is_found_and_undoing_it_clears_it(project):
    _, a, b, base = project
    assert heap_changes.changes(base) == {"changed": [], "rebuilt": False, "unknown": ""}
    a.write_text("a2 longer")
    assert heap_changes.changes(base) == {"changed": [{"file": str(a), "session": "Low"}], "rebuilt": False, "unknown": ""}
    a.write_text("a1")
    assert heap_changes.changes(base)["changed"] == []
    b.unlink()
    assert heap_changes.changes(base)["changed"] == [{"file": str(b), "session": "Top"}]


def test_a_rebuild_is_seen_and_the_running_prover_stays_outdated(project):
    heaps, _, b, base = project
    b.write_text("b2 longer")
    _build(heaps, "Top", [b], ["Low"])
    state = heap_changes.changes(base)
    assert state["rebuilt"] is True and state["changed"] == [{"file": str(b), "session": "Top"}]


def test_a_session_without_a_record_has_no_changes():
    assert heap_changes.take_start("unknown") is None
    state = heap_changes.changes(None)
    assert (state["changed"], state["rebuilt"]) == ([], False) and state["unknown"]  # so: never clean


def _pool(monkeypatch, states):
    """A pool whose server answers `states[session_id]`."""
    pool, log = LspPool(), []

    class Client:
        async def heap_changes(self, session_id, lease_id=None):
            return states.get(session_id, {"changed": [], "rebuilt": False})

        async def close_session(self, session_id, lease_id=None):
            log.append(f"closed {session_id}")

        async def release_session(self, session_id, lease_id=None):
            log.append(f"released {session_id}")

    async def client():
        return Client()

    async def create(path, group, heap, _label, release_old=True):
        log.append("created")
        return FileBinding(path, "new", "l2", group, heap)

    monkeypatch.setattr(pool, "client", client)
    monkeypatch.setattr(pool, "_create_binding", create)
    return pool, log


CHANGED = [{"file": "/p/A.thy", "session": "Low"}]


def test_the_result_names_the_file_until_the_heap_is_rebuilt(monkeypatch):
    states = {"old": {"changed": CHANGED, "rebuilt": False}}
    pool, log = _pool(monkeypatch, states)
    b = FileBinding("/p/X.thy", "old", "l", "g", "Top", cached_text="t", verdict={"heap_changed": CHANGED})
    asyncio.run(heap_state.refresh(pool, b))
    pool._note_verdict(b)
    result = {}
    heap_state.attach(result, b.heap_outdated)
    assert result["heap_outdated"]["files"] == ["/p/A.thy"] and "NOT in effect" in result["heap_outdated"]["note"]
    assert b.session_id == "old" and log == []
    states["old"]["rebuilt"] = True
    asyncio.run(heap_state.refresh(pool, b))
    assert (b.session_id, b.cached_text) == ("new", None)
    b.verdict = {"heap_changed": []}  # of the check on the new session
    pool._note_verdict(b)
    assert b.heap_outdated is None
    assert log == ["created", "closed old"]


def test_a_session_on_an_old_heap_is_closed_not_kept_warm(monkeypatch):
    pool, log = _pool(monkeypatch, {"old": {"changed": CHANGED, "rebuilt": False}})
    asyncio.run(pool._safe_release(FileBinding("/p/X.thy", "old", "l", "g", "Top")))
    asyncio.run(pool._safe_release(FileBinding("/p/Y.thy", "ok", "l", "g", "Top")))
    assert log == ["closed old", "released ok"]


def test_a_warm_scratch_session_on_an_old_heap_is_replaced(monkeypatch):
    pool, log = _pool(monkeypatch, {"old": {"changed": CHANGED, "rebuilt": True}})
    key = pool.scratch_key("g", "Top", ["Main"], None)

    async def go():
        pool._scratch[key] = asyncio.Queue()
        pool._scratch[key].put_nowait(("old", "l", 0.0))
        pool._scratch[key].put_nowait(("ok", "l", 0.0))
        pool._scratch_counts[key] = 2
        return await heap_state.fresh_scratch(pool, key)

    assert asyncio.run(go()) == ("ok", "l") and log == ["closed old"]
