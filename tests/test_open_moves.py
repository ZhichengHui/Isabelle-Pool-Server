"""isabelle_open on a file that is open: another heap or task group moves it, and the answer says so."""
from __future__ import annotations

import asyncio

import pytest

from mcp_servers.lsp import heap_state
from mcp_servers.lsp.binding import FileBinding
from mcp_servers.lsp.pool import LspPool


def _pool(monkeypatch, fail=False):
    pool, log = LspPool(), []

    async def create(path, group, heap, label, release_old=True):
        if fail:
            raise RuntimeError("no such heap")
        log.append(("new", group, heap, release_old))
        return FileBinding(path, "s2", "l2", group, heap_session=heap)

    async def destroy(binding):
        log.append(("closed", binding.session_id))

    monkeypatch.setattr(pool, "_create_binding", create)
    monkeypatch.setattr(pool, "_safe_destroy", destroy)
    binding = FileBinding("/p/F.thy", "s1", "l1", "g", heap_session="HA", cached_text="t",
                          last_report={"commands": []})
    return pool, binding, log


def test_another_heap_moves_the_file(monkeypatch):
    pool, b, log = _pool(monkeypatch)
    said = asyncio.run(heap_state.follow(pool, b, None, "HB"))
    assert log == [("new", "g", "HB", False), ("closed", "s1")]
    assert (b.session_id, b.heap_session, b.cached_text, b.last_report) == ("s2", "HB", None, None)
    assert "was open with task_group='g', heap_session='HA'" in said and "heap_session='HB'" in said
    assert pool._bindings["/p/F.thy"] is b


def test_another_group_moves_the_file(monkeypatch):
    pool, b, log = _pool(monkeypatch)
    assert asyncio.run(heap_state.follow(pool, b, "g2", None)) and (b.task_group, b.heap_session) == ("g2", None)


@pytest.mark.parametrize("group,heap", [(None, None), ("g", None), (None, "HA"), ("g", "HA")])
def test_the_same_settings_keep_the_session(monkeypatch, group, heap):
    pool, b, log = _pool(monkeypatch)
    assert asyncio.run(heap_state.follow(pool, b, group, heap)) is None and log == [] and b.session_id == "s1"


def test_when_the_new_heap_cannot_be_used_the_file_stays_open(monkeypatch):
    pool, b, log = _pool(monkeypatch, fail=True)
    with pytest.raises(RuntimeError):
        asyncio.run(heap_state.follow(pool, b, None, "HB"))
    assert log == [] and b.session_id == "s1" and "still open with task_group='g', heap_session='HA'" in b.heap_note
