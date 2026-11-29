"""The server's session-start answers are worded honestly, and point the agent at building its own
heap (the server builds none on its own)."""
import asyncio
import json

import httpx

from mcp_servers.common.guard import make_guard
from mcp_servers.common.memory_advice import ToolNames
from mcp_servers.common.registry import SessionRegistry
from mcp_servers.lsp.heap_notes import join_notes


def test_join_notes():
    assert join_notes(None, None) is None
    assert join_notes("a", None, "b") == "a b"


def _guard():
    async def get_client():
        class C:
            last_memory_state = "ok"
        return C()

    tools = ToolNames(release_idle="r()", close="c()", list_sessions="l()",
                      memory_status="m()", reopen="reopen")
    return make_guard(registry=SessionRegistry(), tools=tools, get_client=get_client,
                      owner_of=lambda a, k: None)


def test_other_failures_are_not_swallowed():
    @_guard()
    async def tool() -> str:
        raise ValueError("boom")

    try:
        asyncio.run(tool())
    except ValueError:
        pass
    else:
        raise AssertionError("a failure must propagate as before")


def _status_error(status, body):
    resp = httpx.Response(status, json=body, request=httpx.Request("POST", "http://gym/x"))
    return httpx.HTTPStatusError(str(status), request=resp.request, response=resp)


def _translated(status, body):
    @_guard()
    async def tool() -> str:
        raise _status_error(status, body)

    return json.loads(asyncio.run(tool()))


def test_session_start_answers_are_translated_honestly():
    out = _translated(504, {"error": "session_start_timeout", "detail": "took longer than 600s"})
    assert out["error"] == "session_start_timeout" and "gateway" not in out["advice"][0]
    assert "isabelle_build_heap" in out["advice"][0]
    out = _translated(409, {"error": "image_not_current", "detail": "Session image X ..."})
    assert out["error"] == "image_not_current" and "out of date" in out["advice"][0]
    assert "does not rebuild" in out["advice"][0]
