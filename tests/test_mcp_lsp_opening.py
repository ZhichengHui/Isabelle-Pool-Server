"""A tool call waits a bounded time for its file to open, whatever the open waits for (opening.py)."""
import asyncio
import json
import time

import httpx
import pytest

from mcp_servers.lsp import opening, server
from mcp_servers.lsp.config import Config
from mcp_servers.lsp.pool import LspPool


@pytest.fixture(autouse=True)
def short(monkeypatch):
    monkeypatch.setattr(opening, "limit", lambda: 0.1)


def test_a_slow_open_answers_and_the_next_call_gets_its_result():
    async def run():
        pool, runs = LspPool(), []

        async def slow():
            runs.append(1)
            opening.stage(pool, "/a.thy", opening.START)
            if len(runs) == 1:
                await asyncio.sleep(0.25)
            return len(runs)

        for _ in range(2):  # the second call waits for the same open, it starts none of its own
            with pytest.raises(opening.StillOpening) as e:
                await opening.bounded(pool, "/a.thy", slow)
            assert e.value.info["waiting_for"] == opening.START and runs == [1]
        assert e.value.info["error"] == "still_opening"
        assert await opening.bounded(pool, "/a.thy", slow) == 2  # opened, then checked anew
        assert pool._opening == {}

    asyncio.run(run())


def test_a_check_after_a_long_open_has_its_full_time():
    async def run():
        pool, runs = LspPool(), []

        async def work():  # the open ends just before the second call's limit; each check takes 0.08
            runs.append(1)
            await asyncio.sleep(0.18 if len(runs) == 1 else 0.08)
            return len(runs)

        with pytest.raises(opening.StillOpening):
            await opening.bounded(pool, "/a.thy", work)
        assert await opening.bounded(pool, "/a.thy", work) == 2

    asyncio.run(run())


def test_an_open_that_failed_between_two_calls_reports_its_error():
    async def run():
        pool = LspPool()

        async def fails():
            await asyncio.sleep(0.15)
            raise ValueError("no such heap")

        with pytest.raises(opening.StillOpening):
            await opening.bounded(pool, "/a.thy", fails)
        await asyncio.sleep(0.1)
        with pytest.raises(ValueError, match="no such heap"):
            await opening.bounded(pool, "/a.thy", fails)
        assert pool._opening == {}

    asyncio.run(run())


def test_isabelle_open_returns_while_the_server_does_not_answer(monkeypatch, tmp_path):
    from mcp_servers.lsp import app

    class Hangs:
        last_memory_state = "ok"

        async def parse_theory_header(self, *_a, **_k):
            return {"imports": ["Main"], "suggested_field": None}

        async def select_image(self, *_a, **_k):
            return {"field": "HOL"}

        async def acquire_session(self, **_k):
            await asyncio.sleep(3600)

    async def client():
        return Hangs()

    pool = LspPool()
    monkeypatch.setattr(pool, "client", client)
    monkeypatch.setattr(app, "pool", pool)
    monkeypatch.setattr(server, "pool", pool)
    f = tmp_path / "A.thy"
    f.write_text("theory A imports Main begin\nend\n")
    started = time.monotonic()
    out = json.loads(asyncio.run(app.isabelle_open(str(f))))
    assert time.monotonic() - started < 5
    assert out["error"] == "still_opening" and "starting an Isabelle session" in out["waiting_for"]


def test_the_limit_leaves_room_for_one_check(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(Config, "OPEN_WAIT", 10.0)
    assert opening.limit() > Config.LOAD_TIMEOUT


def test_a_client_timeout_has_a_text():
    @server._answer_opening
    async def fn():
        raise httpx.ReadTimeout("")

    out = json.loads(asyncio.run(fn()))
    assert out["error"] == "server_timeout" and "did not answer" in out["detail"]
