"""Heap builds in the background, and heaps judged by their build database (P3 and P7 of the
2026-12 agent runs)."""
from __future__ import annotations

import asyncio
import json
import re
import shlex
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from server.app.core.config import Heap
from server.app.dependencies import get_heap_pool, get_session_manager
from server.app.main import app
from server.app.services import build_process, heap_build_log, heap_freshness
from server.app.services.heap_pool import (
    HeapCrossGroup, HeapNameTaken, HeapNotFound, HeapNotReady, HeapPool, _project_hash)
from tests.heap_fakes import fake_isabelle, write_image

NOISE = "[0.012s][warning][os] Invalid processor id reported by the operating system (got 64)\n"
LOG = (NOISE + "Building H ...\nH: theory H.A\nH: theory H.B 40%\n" + NOISE).encode()


def _project(tmp_path, name="proj", root=None, theories=("A", "B")):
    proj = tmp_path / name
    proj.mkdir()
    for t in theories:
        (proj / f"{t}.thy").write_text(f"theory {t} imports Main begin\nend\n")
    (proj / "ROOT").write_text(root or "session H = HOL +\n  theories\n    A\n    B\n")
    return proj


def _pool(tmp_path):
    return HeapPool(state_dir=str(tmp_path / "state"), allowed_roots=[str(tmp_path)])


@pytest.fixture
def http(tmp_path, monkeypatch):
    """The routes over a real pool, in one event loop (`with`), answering after 0.2 s."""
    class _Manager:
        def require_memory_for_build(self, _kind):
            return None

    monkeypatch.setattr(Heap, "ALLOWED_ROOTS", [str(tmp_path)])
    monkeypatch.setattr(Heap, "BUILD_WAIT_S", 0.2)
    pool = _pool(tmp_path)
    app.dependency_overrides[get_session_manager] = _Manager
    app.dependency_overrides[get_heap_pool] = lambda: pool
    monkeypatch.setattr(app.router, "lifespan_context", _no_lifespan)
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


class _no_lifespan:
    def __init__(self, _app):
        pass

    async def __aenter__(self):
        return None

    async def __aexit__(self, *_):
        return None


def _build(client, proj, group="g", **more):
    return client.post("/api/v1/heaps/build", json={"task_group": group, "project": str(proj), **more})


# ------------------------------------------------------------------ P3 a

def test_a_long_build_is_answered_at_once_and_joined(tmp_path, monkeypatch, http):
    commands = fake_isabelle(monkeypatch, tmp_path, delay=1.0, out=LOG)
    proj = _project(tmp_path)
    first = _build(http, proj).json()
    assert first["state"] == "building" and first["elapsed_s"] < 1 and first["theory"] == "H.B 40%"
    assert first["time_limit_s"] == Heap.BUILD_TIMEOUT_S == 14400
    assert "isabelle_build_heap(task_group='g'" in first["message"] and "14400 s" in first["message"]
    assert "theory H.A" in first["build_log_tail"] and "Invalid processor" not in first["build_log_tail"]
    status = http.get(f"/api/v1/heaps/g/{proj}").json()  # the live log, not only the final one
    assert status["state"] == "building" and "theory H.B" in status["build_log_tail"]
    states = [status["state"]]
    while states[-1] == "building":
        states.append(_build(http, proj).json()["state"])
    assert states[-1] == "built" and len(states) > 2 and len(commands) == 1  # one build in all


def test_a_build_without_a_theory_yet_does_not_name_one(tmp_path, monkeypatch, http):
    fake_isabelle(monkeypatch, tmp_path, delay=0.4, out=b"")
    first = _build(http, _project(tmp_path)).json()
    assert first["state"] == "building" and first["theory"] is None and "works on" not in first["message"]


def test_a_result_nobody_saw_is_handed_out_until_the_sources_change(tmp_path, monkeypatch, http):
    commands = fake_isabelle(monkeypatch, tmp_path, returncode=1, delay=0.4, out=b"*** bad\n")
    proj = _project(tmp_path)
    assert _build(http, proj).json()["state"] == "building"
    http.portal.call(asyncio.sleep, 0.6)
    late = _build(http, proj).json()
    assert late["state"] == "failed" and "*** bad" in late["error"] and len(commands) == 1
    assert _build(http, proj).json()["state"] == "building" and len(commands) == 2  # seen: a new build
    http.portal.call(asyncio.sleep, 0.6)
    (proj / "A.thy").write_text("theory A imports Main begin (* repaired *) end")
    assert _build(http, proj).json()["state"] == "building" and len(commands) == 3


def test_a_waiting_build_says_queued(tmp_path, monkeypatch, http):
    monkeypatch.setattr(Heap, "MAX_CONCURRENT_BUILDS", 1)
    fake_isabelle(monkeypatch, tmp_path, delay=2, out=LOG)
    a = _project(tmp_path, "a")
    b = _project(tmp_path, "b", "session K = HOL +\n  theories\n    A\n")
    assert _build(http, a).json()["state"] == "building"
    second = _build(http, b).json()
    assert second["state"] == "queued" and "H of group 'g'" in second["message"]
    http.post("/api/v1/heaps/cancel", json={"task_group": "g", "project": str(a)})
    assert _build(http, b).json()["state"] == "building"


def test_cancel_stops_the_build(tmp_path, monkeypatch, http):
    fake_isabelle(monkeypatch, tmp_path, delay=30, out=LOG)
    proj = _project(tmp_path)
    _build(http, proj)
    out = http.post("/api/v1/heaps/cancel", json={"task_group": "g", "project": str(proj)}).json()
    assert out["state"] == "failed" and "cancelled after" in out["message"]
    again = http.post("/api/v1/heaps/cancel", json={"task_group": "g", "project": str(proj)})
    assert again.status_code == 404 and "no build is queued or running" in again.json()["detail"]


def test_cancelling_a_queued_rebuild_keeps_the_old_heap(tmp_path, monkeypatch):
    monkeypatch.setattr(Heap, "MAX_CONCURRENT_BUILDS", 1)
    pool = _pool(tmp_path)
    a = _project(tmp_path, "a")
    b = _project(tmp_path, "b", "session K = HOL +\n  theories\n    A\n")

    async def run():
        fake_isabelle(monkeypatch, tmp_path)
        await pool.build("g", str(b))
        fake_isabelle(monkeypatch, tmp_path, delay=30)
        await pool.start_build("g", str(a))
        await asyncio.sleep(0.05)
        await pool.start_build("g", str(b))
        await pool.cancel_build("g", str(b))
        assert pool.resolve_for_session("g", "K")["status"] == "ready"
        await pool.stop_builds()
    asyncio.run(run())


def test_the_time_limit_is_named(tmp_path, monkeypatch):
    monkeypatch.setattr(Heap, "BUILD_TIMEOUT_S", 0.1)
    fake_isabelle(monkeypatch, tmp_path, delay=5, out=LOG)
    monkeypatch.setattr(build_process, "TERM_GRACE_S", 0.1)
    pool, proj = _pool(tmp_path), _project(tmp_path)

    async def run():
        entry = await pool.start_build("g", str(proj))
        await pool.wait(entry, 5)
        return pool.view(entry)
    out = asyncio.run(run())
    assert out["state"] == "failed"
    assert "ISABELLE_HEAP_POOL_BUILD_TIMEOUT_S" in out["error"] and "H.B 40%" in out["error"]


# ------------------------------------------------------------------ P3 c

def test_every_error_line_from_the_first_on():
    log = NOISE + "H FAILED\n" + "".join(f"*** error {i}\n{NOISE}" for i in range(300)) + "Finished at x\n"
    text = heap_build_log.failure(log, 1, "/log")
    assert text.startswith("*** error 0\n*** error 1\n") and "*** error 299" in text
    assert text.endswith("return code 1") and "processor" not in text
    cut = heap_build_log.failure("*** " + "x" * 99 + "\n" + "*** y\n" * 9000, 1, "/log")
    assert cut.startswith("*** xxx") and "more error lines in /log" in cut


def test_a_prover_that_ended_without_a_message_is_said_so():
    text = heap_build_log.failure(NOISE + "H: theory H.A\nH FAILED\nlast words\n", 137, "/log")
    assert "without an error message" in text and "last words" in text and "return code 137 (a process was killed" in text
    assert "processor" not in text


def test_the_theory_named_is_one_that_is_not_finished():
    log = "H: theory H.A\nH: theory H.B\nH: theory H.A 50%\nH: theory H.A 100% (0.188s cumulated time)\n"
    assert heap_build_log.theory(log) == "H.B" and heap_build_log.theory("Building H ...") is None


def test_a_long_command_is_reported_once():
    log = "H: theory H.B\n" + "".join(
        f'H: command "by" running for {t}.019s (line 2 of theory "H.B")\n' for t in range(20, 900, 2))
    assert heap_build_log.tail(log).count("running for") == 1
    assert heap_build_log.running(log) == 'command "by" running for 898.019s (line 2 of theory "H.B")'
    assert heap_build_log.running(log + "H: theory H.C\n") is None


# ------------------------------------------------------------------ P7 a, b

@pytest.fixture
def built(tmp_path, monkeypatch):
    """Heap H of `proj`: A.thy of the directory and Out.thy outside it. K is a second session."""
    fake_isabelle(monkeypatch, tmp_path)
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "Out.thy").write_text("theory Out imports Main begin end")
    root = ("chapter C\nsession H = HOL +\n  description \\<open>the session\\<close>\n"
            "  theories\n    A\n    \"../other/Out\"\n")
    proj = _project(tmp_path, root=root)
    pool = _pool(tmp_path)
    asyncio.run(pool.build("g", str(proj)))
    return pool, proj, tmp_path


def test_an_undone_edit_is_accepted(built):
    pool, proj, _ = built
    text = (proj / "A.thy").read_text()
    (proj / "A.thy").write_text(text + "(* edit *)")
    with pytest.raises(HeapNotReady) as exc:
        pool.resolve_for_session("g", "H")
    said = str(exc.value)
    assert str(proj / "A.thy") in said and "'g'" in said and str(proj) in said
    assert f"isabelle_build_heap(task_group='g', project='{proj}', session_name='H')" in said
    (proj / "A.thy").write_text(text)
    assert pool.resolve_for_session("g", "H")["status"] == "ready"


def test_a_stored_stale_binds_nobody(built):
    pool, proj, tmp_path = built
    path = pool._manifest_path("g", str(proj), "H")
    path.write_text(json.dumps({**json.loads(path.read_text()), "status": "stale"}))
    assert _pool(tmp_path).resolve_for_session("g", "H")["status"] == "ready"


def test_drafts_do_not_count_and_outside_theories_do(built):
    pool, proj, tmp_path = built
    (proj / "B.thy").write_text("changed, but in no session")
    (proj / "Draft.thy").write_text("new")
    assert pool.resolve_for_session("g", "H")
    (tmp_path / "other" / "Out.thy").write_text("theory Out imports Main begin (* 2 *) end")
    with pytest.raises(HeapNotReady, match="other/Out.thy"):
        pool.resolve_for_session("g", "H")


def test_of_root_only_the_own_entry_counts(built):
    pool, proj, _ = built
    root = proj / "ROOT"
    text = root.read_text()
    root.write_text("(* note *)\n" + text.replace("the session", "words") + "\nsession K = HOL +\n  theories B\n")
    assert pool.resolve_for_session("g", "H")
    root.write_text(text + "    B\n")
    with pytest.raises(HeapNotReady, match="entry of session H"):
        pool.resolve_for_session("g", "H")


def test_root_entries():
    text = ('chapter "X"\nsession "A-B" in "d" = HOL + (* session No = *)\n'
            '  description \\<open>session No = \\<open>x\\<close> theories\\<close>\n  theories T\n'
            'session C = "A-B" +\n  description ‹session D›\n  theories U')
    assert list(heap_freshness.root_entries(text)) == ["A-B", "C"]
    assert heap_freshness.root_entries(text)["C"] == 'chapter X session C = "A-B" + theories U'


def test_an_image_built_from_elsewhere_is_not_this_heap(built):
    pool, _, tmp_path = built
    other = _project(tmp_path, "v2")
    write_image(tmp_path / "fake_heaps", "H", [other / "A.thy"])
    with pytest.raises(HeapNotReady, match="built from other files"):
        pool.resolve_for_session("g", "H")


# ------------------------------------------------------------------ P7 c, d, e

TWO = "session H = HOL +\n  theories\n    A\nsession K = HOL +\n  theories\n    B\n"


def test_two_sessions_of_one_directory(tmp_path, monkeypatch):
    fake_isabelle(monkeypatch, tmp_path)
    proj, pool = _project(tmp_path, root=TWO), _pool(tmp_path)
    asyncio.run(pool.build("g", str(proj), "H"))
    asyncio.run(pool.build("g", str(proj), "K"))
    for p in (pool, _pool(tmp_path)):  # also after a restart
        assert p.resolve_for_session("g", "H")["session_name"] == "H"
        assert p.resolve_for_session("g", "K", str(proj))["session_name"] == "K"
        with pytest.raises(HeapNotReady, match="H, K"):
            p.get("g", str(proj))


def test_a_manifest_of_the_older_key_is_read(built):
    pool, proj, tmp_path = built
    path = pool._manifest_path("g", str(proj), "H")
    entry = json.loads(path.read_text())
    entry["theory_files"] = [{"path": str(proj / n), "sha256": "0", "mtime": 0} for n in ("A.thy", "B.thy")]
    old = path.with_name(f"{_project_hash(str(proj))}.json")
    old.write_text(json.dumps({k: v for k, v in entry.items() if k not in ("error", "ended_at")}))
    path.unlink()
    assert _pool(tmp_path).resolve_for_session("g", "H") and path.exists() and not old.exists()


def test_a_name_used_elsewhere_is_refused_before_the_build(built, monkeypatch):
    pool, proj, tmp_path = built
    commands = fake_isabelle(monkeypatch, tmp_path)
    v2 = _project(tmp_path, "v2")
    with pytest.raises(HeapNameTaken) as exc:
        asyncio.run(pool.build("two", str(v2)))
    assert "group 'g'" in str(exc.value) and "replace" not in str(exc.value) and not commands
    with pytest.raises(HeapNameTaken):  # another group's heap is not replaced
        asyncio.run(pool.build("two", str(v2), replace=True))
    with pytest.raises(HeapNameTaken) as exc:
        asyncio.run(pool.build("g", str(v2)))
    assert (f"isabelle_build_heap(task_group='g', project='{v2}', session_name='H', replace=True)"
            in str(exc.value)) and str(proj) in str(exc.value)
    asyncio.run(pool.build("g", str(v2), replace=True))
    assert pool.resolve_for_session("g", "H")["project"] == str(v2)
    assert pool.get("g", str(proj)) is None


def test_a_name_is_free_when_its_directory_is_gone(built):
    pool, proj, tmp_path = built
    v2 = _project(tmp_path, "v2")
    shutil.move(proj, tmp_path / "gone")
    assert asyncio.run(pool.build("two", str(v2)))["status"] == "ready"


def test_missing_heaps_are_explained(built):
    pool, proj, _ = built
    with pytest.raises(HeapCrossGroup) as exc:
        pool.resolve_for_session("default", "H")
    assert "task_group='g', heap_session='H'" in str(exc.value) and "no task_group is given" in str(exc.value)
    with pytest.raises(HeapNotFound) as nf:
        pool.resolve_for_session("g", "Nope")
    assert str(nf.value).startswith("no heap for group") and f"H (directory {proj})" in str(nf.value)


# ------------------------------------------------------------------ the command line client

def test_the_cli_waits_until_the_build_has_ended():
    from pool_cli import cli
    answers = [{"state": "queued", "session_name": "H"},
               {"state": "building", "session_name": "H", "theory": "H.B", "elapsed_s": 50.2},
               {"state": "failed", "session_name": "H", "error": "*** bad"}]
    calls, shown = [], []

    class _Client:
        async def heap_build(self, group, project, session_name=None, replace=False):
            calls.append((session_name, replace))
            return answers[len(calls) - 1]

    class _Out:
        def progress(self, text, force=False):
            shown.append(text)

    args = cli.parser().parse_args(["build-heap", "g", "/p", "--replace"])
    result = asyncio.run(cli.cmd_build_heap(_Client(), None, _Out(), args))
    assert result["error"] == "*** bad"  # the exit code of a result with an error is 1
    assert calls == [(None, True), ("H", False), ("H", False)]
    assert shown == ["heap g//p: queued, 0s", "heap g//p: building, 50s, theory H.B"]


def test_a_small_heap_is_stored_without_the_sharing_pass(tmp_path, monkeypatch):
    """`isabelle build -b` walks through the library heaps before it writes a heap (100-120 s for
    one lemma): Poly/ML gets Isabelle's command line with that step only under a condition on the
    size, and otherwise unchanged. tests/live/heap_sharing.py runs it with Isabelle."""
    commands = fake_isabelle(monkeypatch, tmp_path)
    asyncio.run(_pool(tmp_path).build("g", str(_project(tmp_path))))
    options = [b for a, b in zip(commands[0], commands[0][1:]) if a == "-o"]
    policy = next((o.split("=", 1)[1] for o in options if o.startswith("process_policy=")), "")
    # Isabelle puts the prefix in front of the command line of `poly` and gives it to bash
    before = "Command_Line.tool (fn () => (Isabelle_Process.init_build (); "
    after = "; ML_Heap.save_child \"/a b/it's $H\"))"
    evals = ["(PolyML.SaveState.loadHierarchy [\"/a b/HOL\"]; PolyML.print_depth 0)",
             before + "ML_Heap.share_common_data ()" + after]
    out = subprocess.run(["bash", "-c", policy + " printf '%s\\0' " + shlex.join(evals)],
                         capture_output=True, text=True, check=True).stdout.split("\0")
    assert out[0] == evals[0]
    assert out[1].startswith(before) and out[1].endswith(after)
    step = out[1][len(before):-len(after)]
    assert re.search(r"if live > \d+ then ML_Heap.share_common_data \(\) else \(\)", step), step


def test_the_image_name_of_an_own_heap_follows_the_rules_of_heap_session(built):
    """A2: `field` naming a stale heap of the group started a session on it."""
    from types import SimpleNamespace

    from server.app.api.v1.routes.sessions import _session_inputs
    pool, proj, _ = built
    request = SimpleNamespace(theories=["H.A"], field="H", task_group="g", heap_session=None, project=None,
                              session_dirs=None)
    by_name = _session_inputs(request, pool)
    by_heap = _session_inputs(SimpleNamespace(**{**vars(request), "field": None, "heap_session": "H"}), pool)
    assert by_name == by_heap
    (proj / "A.thy").write_text("theory A imports Main begin (* 2 *) end")
    with pytest.raises(HeapNotReady, match="stale"):
        _session_inputs(request, pool)
