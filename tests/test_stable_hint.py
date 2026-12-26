"""stable_hint: a new session that checks an unchanged imported theory from source again says so."""
import asyncio

from mcp_servers.lsp import stable_hint


def test_only_theories_checked_from_source_count(tmp_path):
    heap = tmp_path / "stable"
    heap.mkdir()
    (heap / "ROOT").write_text('session S = "T" + theories A\n')
    watched = [str(heap / "A.thy"), str(tmp_path / "B.thy"), str(heap / "ROOT")]
    assert stable_hint.checked_from_source(watched, "S", [str(heap)]) == [str(tmp_path / "B.thy")]
    # opened on no heap: every watched theory is checked from source (ROOT files are not theories)
    assert stable_hint.checked_from_source(watched, None, [str(heap)]) == watched[:2]


def test_the_note_names_only_theories_that_did_not_change(tmp_path):
    a, b = tmp_path / "A.thy", tmp_path / "B.thy"
    a.write_text("theory A imports Main begin end")
    b.write_text("theory B imports Main begin end")
    seen = {}
    assert stable_hint.unchanged_note([str(a), str(b)], seen) is None  # first check: nothing known
    b.write_text("theory B imports Main begin lemma x: True by simp end")
    note = stable_hint.unchanged_note([str(a), str(b)], seen)
    assert note is not None and str(a) in note and str(b) not in note
    assert "Heaps" in note and "1 imported theory" in note
    assert "checks it again" in note and "them" not in note
    assert stable_hint.unchanged_note([], seen) is None


def _pool(monkeypatch, tmp_path, reused):
    from mcp_servers.lsp import pool as pool_mod

    imp = tmp_path / "B.thy"
    imp.write_text("theory B imports Main begin end")
    (tmp_path / "A.thy").write_text("theory A imports B begin end")
    n = [0]

    class Client:
        async def acquire_session(self, **kw):
            n[0] += 1
            return {"session_id": f"s{n[0]}", "lease_id": f"l{n[0]}", "reused": reused}

    async def ctx(c, text, canon, heap_session, *_):
        return [str(tmp_path / "B")], "HOL", ()

    async def files(c, imports, canon, dirs):
        return [str(imp)]

    p = pool_mod.LspPool()

    async def client():
        return Client()

    monkeypatch.setattr(p, "client", client)
    monkeypatch.setattr(pool_mod, "file_context", ctx)
    monkeypatch.setattr(pool_mod.import_watch, "import_files", files)
    monkeypatch.setattr(pool_mod.lease_renewal, "ensure", lambda pool: None)
    monkeypatch.setattr(pool_mod.idle_release, "ensure", lambda pool: None)
    return p, str(tmp_path / "A.thy"), str(imp)


def test_a_second_new_session_on_an_unchanged_import_carries_the_note(monkeypatch, tmp_path):
    p, f, imp = _pool(monkeypatch, tmp_path, reused=False)
    first = asyncio.run(p._create_binding(f, None, None, None, release_old=False))
    assert first.heap_note is None
    second = asyncio.run(p._create_binding(f, None, None, None, release_old=False))
    assert second.heap_note is not None and imp in second.heap_note


def test_a_reused_session_checked_nothing_and_carries_no_note(monkeypatch, tmp_path):
    p, f, _ = _pool(monkeypatch, tmp_path, reused=True)
    asyncio.run(p._create_binding(f, None, None, None, release_old=False))
    second = asyncio.run(p._create_binding(f, None, None, None, release_old=False))
    assert second.heap_note is None
