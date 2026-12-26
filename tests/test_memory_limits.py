"""Stage D memory limits: the per-session memory guard (soft limit), cgroup scopes for session
provers and builds, and the one shared bound on heap builds."""
import asyncio
import json
import logging
import os
import stat
import types

import pytest

from server.app.core.config import Heap, Memory
from server.app.services import build_process, cgroup_scope, memory_guard as mg
from server.app.services import heap_pool as hp
from server.app.services.memory_guard import MemoryGuard, annotate_report, memory_kind_since

GB = 2**30


class FakeRaw:
    def __init__(self, heap_text, running=()):
        self.heap_text = heap_text
        self.running = list(running)
        self.cancel_running_calls = 0

    def ml_heap(self):
        return self.heap_text

    def cancel_running_commands(self):
        self.cancel_running_calls += 1
        out, self.running = self.running, []
        return json.dumps(out)


class FakeSession:
    def __init__(self, raw, attempts=0):
        self.session_id = "s1"
        self.status = "ready"
        self.backend = types.SimpleNamespace(raw=raw)
        self.attempts = attempts
        self.cancel_reasons = []

    def cancel_attempts(self, reason):
        self.cancel_reasons.append(reason)
        n, self.attempts = self.attempts, 0
        return n


def stats(in_use_gb, gcs=1, reserved_gb=15):
    size = int(reserved_gb * GB)
    return "\n".join([f"size_heap={size}", f"size_heap_free_last_GC={size - int(in_use_gb * GB)}",
                      f"full_GCs=0", f"partial_GCs={gcs}", "age_ms=300"])


def guard(*sessions, maxheap_mb=16384):
    sm = types.SimpleNamespace(_lru={i: s for i, s in enumerate(sessions)})
    return MemoryGuard(sm, maxheap_mb, fraction=0.75, interval_s=5)


def test_heap_in_use_is_reserved_minus_free_after_the_last_gc():
    s = mg.parse_heap(stats(3.0) + "\nbogus\nnow=1.5")
    assert mg.heap_in_use(s) == 3 * GB and s["now"] == 1
    assert mg.heap_in_use({}) is None
    # a large reserved heap with little in use is NOT over the limit (it does not shrink)
    sess = FakeSession(FakeRaw(stats(2.0, reserved_gb=15.9)), attempts=3)
    assert guard(sess).tick() == [] and sess.cancel_reasons == []


def test_over_the_limit_running_candidates_are_cancelled_with_reason_memory():
    raw = FakeRaw(stats(12.5), running=[{"line": 9, "kind": "by"}])
    sess = FakeSession(raw, attempts=3)
    g = guard(sess)
    [action] = g.tick()
    assert sess.cancel_reasons == ["memory"]
    assert action["candidates_cancelled"] == 3 and action["commands_cancelled"] == []
    assert raw.cancel_running_calls == 0  # the file's commands are left alone
    # no GC since the cancel: the figures are still the cancelled work's -> nothing again
    assert g.tick() == [] and sess.cancel_reasons == ["memory"]
    # after a GC, still over the limit and no attempt running: the running command goes
    raw.heap_text = stats(12.5, gcs=2)
    [action] = g.tick()
    assert action["commands_cancelled"] == [{"line": 9, "kind": "by"}]
    assert sess.memory_cancelled_lines == {9}


def test_under_the_limit_nothing_is_cancelled():
    raw = FakeRaw(stats(12.0 - 0.01), running=[{"line": 9, "kind": "by"}])
    sess = FakeSession(raw, attempts=2)
    assert guard(sess).tick() == []
    assert sess.cancel_reasons == [] and raw.cancel_running_calls == 0
    assert sess.guard_heap["size_heap"] == 15 * GB  # the reading is kept for the listings


def test_nothing_running_means_no_action_and_no_hold():
    raw = FakeRaw(stats(13.0))
    sess = FakeSession(raw)
    g = guard(sess)
    assert g.tick() == [] and getattr(sess, "guard_hold_gc", None) is None
    raw.running = [{"line": 4, "kind": "value"}]
    assert g.tick()[0]["commands_cancelled"] == [{"line": 4, "kind": "value"}]


def test_a_broken_session_does_not_stop_the_check_of_the_others():
    class Broken(FakeRaw):
        def ml_heap(self):
            raise RuntimeError("gateway gone")
    bad = FakeSession(Broken(""))
    good = FakeSession(FakeRaw(stats(13.0)), attempts=1)
    good.session_id = "s2"
    assert [a["session_id"] for a in guard(bad, good).tick()] == ["s2"]


def _report(status="failed", text="Interrupt"):
    return {"commands": [
        {"node_line": 5, "kind": "lemma", "status": "ok", "messages": []},
        {"node_line": 9, "kind": "value", "status": status,
         "messages": [{"sev": "error", "text": text}] if text else []}]}


def test_the_next_report_marks_the_cancelled_command_with_error_kind_memory():
    sess = types.SimpleNamespace(memory_cancelled_lines={9}, memory_cancel_at=100.0)
    rep = _report()
    assert annotate_report(sess, rep, started_at=200.0)
    assert rep["error_kind"] == "memory"
    texts = [m["text"] for m in rep["commands"][1]["messages"]]
    assert texts[0] == "Interrupt" and "memory guard" in texts[1]
    assert annotate_report(sess, rep, started_at=300.0)  # idempotent: one guard message
    assert len(rep["commands"][1]["messages"]) == 2
    # a report taken before the cancel took effect (still running) keeps the mark
    assert not annotate_report(sess, _report(status="running", text=None), started_at=350.0)
    assert sess.memory_cancelled_lines == {9}
    # a cancelled command has no message of its own: the guard's message is its only one
    bare = _report(text=None)
    assert annotate_report(sess, bare, started_at=360.0)
    assert [m["text"] for m in bare["commands"][1]["messages"]] == [mg._text()]
    # the command was changed and runs fine now: the mark is gone
    ok = _report(status="ok", text=None)
    assert not annotate_report(sess, ok, started_at=400.0) and "error_kind" not in ok
    assert sess.memory_cancelled_lines == set()


def test_a_cancel_during_the_request_marks_interrupted_commands():
    sess = types.SimpleNamespace(memory_cancelled_lines=set(), memory_cancel_at=150.0)
    rep = _report()
    assert annotate_report(sess, rep, started_at=100.0) and rep["error_kind"] == "memory"
    other = _report(text="Failed to apply proof method")  # an ordinary failure is not marked
    sess2 = types.SimpleNamespace(memory_cancelled_lines=set(), memory_cancel_at=150.0)
    assert not annotate_report(sess2, other, started_at=100.0)
    assert memory_kind_since(sess, 100.0) == "memory" and memory_kind_since(sess, 151.0) is None
    assert memory_kind_since(types.SimpleNamespace(), 0.0) is None


class StepRaw(FakeRaw):
    """running_commands / cancel_commands of backend_memory.scala (step time limit)."""

    def __init__(self, running=()):
        super().__init__(stats(1.0))
        self.cmds = list(running)  # {id, line, kind} running now
        self.cancelled_ids = []
        self.listed = 0

    def running_commands(self):
        self.listed += 1
        return json.dumps(self.cmds)

    def cancel_commands(self, ids):
        want = {int(x) for x in ids.split(",")}
        out = [c for c in self.cmds if c["id"] in want]
        self.cancelled_ids += sorted(want)
        self.cmds = [c for c in self.cmds if c["id"] not in want]
        return json.dumps(out)


def step_guard(sess, limit):
    sm = types.SimpleNamespace(_lru={0: sess})
    return MemoryGuard(sm, 16384, fraction=0.75, interval_s=5, step_limit_s=limit)


def test_the_step_limit_cancels_only_a_command_seen_running_for_the_limit():
    raw = StepRaw([{"id": 7, "line": 3, "kind": "by"}])
    sess = FakeSession(raw)
    g = step_guard(sess, 60)
    assert g.tick(now=1000.0) == [] and g.tick(now=1030.0) == []  # first seen at 1000
    raw.cmds.append({"id": 8, "line": 5, "kind": "by"})          # another one starts at 1055
    assert g.tick(now=1055.0) == []
    acts = g.tick(now=1060.0)
    assert raw.cancelled_ids == [7] and acts[0]["commands_cancelled"] == [
        {"id": 7, "line": 3, "kind": "by"}]
    assert sess.cancelled_why == {7: "step_timeout"}
    assert g.tick(now=1100.0) == []        # 8 has run 45 s only
    g.tick(now=1115.0)
    assert raw.cancelled_ids == [7, 8]
    # a command that stops running and starts again later is timed from its new start
    raw.cmds = [{"id": 9, "line": 6, "kind": "by"}]
    g.tick(now=1200.0)
    raw.cmds = []
    g.tick(now=1205.0)
    raw.cmds = [{"id": 9, "line": 6, "kind": "by"}]
    assert g.tick(now=1210.0) == [] and g.tick(now=1265.0) == []
    assert raw.cancelled_ids == [7, 8]
    # run again after an edit before it (same command id, new execs): timed from zero
    raw.cmds = [{"id": 10, "execs": [1], "line": 7, "kind": "by"}]
    g.tick(now=1300.0)
    raw.cmds = [{"id": 10, "execs": [2], "line": 7, "kind": "by"}]
    assert g.tick(now=1340.0) == [] and g.tick(now=1395.0) == []
    g.tick(now=1400.0)
    assert raw.cancelled_ids == [7, 8, 10]


def test_no_step_limit_lists_nothing():
    raw = StepRaw([{"id": 7, "line": 3, "kind": "by"}])
    g = step_guard(FakeSession(raw), 0)
    assert g.tick(now=0.0) == [] and g.tick(now=10_000.0) == [] and raw.listed == 0


def test_a_step_timeout_is_marked_by_command_id_in_every_report_until_the_command_is_ok():
    sess = types.SimpleNamespace(memory_cancelled_lines=set(), cancelled_why={7: "step_timeout"})

    def rep(line, status):
        return {"commands": [
            {"id": 3, "node_line": 1, "kind": "lemma", "status": "ok", "messages": []},
            {"id": 7, "node_line": line, "kind": "by", "status": status, "messages": []}]}
    first = rep(3, "failed")
    assert annotate_report(sess, first, started_at=0.0) == "step_timeout"
    assert first["error_kind"] == "step_timeout"
    assert "step time limit" in first["commands"][1]["messages"][0]["text"]
    later = rep(5, "failed")  # the same command (same PIDE id) at another line
    assert annotate_report(sess, later, started_at=10.0) == "step_timeout"
    assert annotate_report(sess, rep(5, "ok"), started_at=20.0) is None  # edited, runs fine
    assert sess.cancelled_why == {}


def _script(tmp_path, name, body):
    p = tmp_path / name
    p.write_text("#!/bin/bash\n" + body + "\n")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


def test_effective_maxheap_is_read_from_the_ml_options(tmp_path):
    isa = _script(tmp_path, "isabelle",
                  'echo \'ML_OPTIONS="--minheap 500 --enablegcsharing --maxheap 16384"\'')
    assert mg.effective_maxheap_mb(isa, 9216) == 16384
    isa_g = _script(tmp_path, "isabelle_g", "echo 'ML_OPTIONS=--maxheap 12G'")
    assert mg.effective_maxheap_mb(isa_g, 9216) == 12288
    none = _script(tmp_path, "isabelle_n", "echo 'ML_OPTIONS=--minheap 500'")
    assert mg.effective_maxheap_mb(none, 9216) == 9216
    assert mg.effective_maxheap_mb(str(tmp_path / "missing"), 9216) == 9216


def test_maxheap_default_is_16384():
    assert Memory.ML_MAXHEAP_MB == 16384 or os.getenv("ISABELLE_ML_MAXHEAP_MB")
    text = open("server/repl/Admin/ensure_settings.sh", encoding="utf-8").read()
    assert 'ISABELLE_ML_MAXHEAP_MB:-16384' in text


@pytest.fixture
def scope_env(monkeypatch):
    monkeypatch.setattr(cgroup_scope, "_state", {"checked": False, "available": False,
                                                 "reason": "not checked"})
    monkeypatch.delenv(cgroup_scope.POLICY_ENV, raising=False)
    monkeypatch.setattr(Memory, "CGROUP_SCOPES", "auto")
    yield
    os.environ.pop(cgroup_scope.POLICY_ENV, None)


def test_without_systemd_run_the_server_runs_unscoped_with_a_warning(tmp_path, monkeypatch,
                                                                     scope_env, caplog):
    fail = _script(tmp_path, "systemd-run", 'echo "Failed to connect to bus" >&2; exit 1')
    monkeypatch.setattr(cgroup_scope, "SYSTEMD_RUN", fail)
    caplog.set_level(logging.WARNING)
    assert cgroup_scope.init() is False
    assert cgroup_scope.POLICY_ENV not in os.environ
    assert cgroup_scope.build_prefix() == [] and build_process.scoped(["isabelle"]) == ["isabelle"]
    assert cgroup_scope.slice_used_bytes() == 0
    assert any("systemd-run --user is not usable" in r.getMessage()
               and "Failed to connect to bus" in r.getMessage() for r in caplog.records)
    # a missing binary is the same case
    monkeypatch.setattr(cgroup_scope, "SYSTEMD_RUN", str(tmp_path / "absent"))
    assert cgroup_scope.init() is False


def test_with_systemd_run_sessions_and_builds_get_their_scopes(tmp_path, monkeypatch, scope_env):
    log = tmp_path / "calls"
    ok = _script(tmp_path, "systemd-run", f'echo "$@" >> {log}; shift 9; exec "$@"')
    monkeypatch.setattr(cgroup_scope, "SYSTEMD_RUN", ok)
    assert cgroup_scope.init() is True
    policy = os.environ[cgroup_scope.POLICY_ENV]
    assert policy.startswith(f"{ok} --user --scope") and "-p MemoryMax=24G" in policy
    assert "-p MemorySwapMax=0" in policy
    assert policy.endswith("--unit={unit}")
    assert f"--slice=ips_pool_" in policy
    prefix = cgroup_scope.build_prefix()
    assert prefix[:3] == [ok, "--user", "--scope"] and "MemoryMax=32G" in prefix
    assert prefix[-2:] == ["-p", "MemorySwapMax=0"]
    # a build runs through the prefix (systemd-run execs it: same pid, same process group)
    rc, timed_out = asyncio.run(build_process.run(["bash", "-c", "echo built"], tmp_path / "b.log"))
    assert (rc, timed_out) == (0, False) and "built" in build_process.tail(tmp_path / "b.log")
    assert "MemoryMax=32G" in log.read_text().splitlines()[-1]


def test_off_means_no_scope_even_when_systemd_run_works(tmp_path, monkeypatch, scope_env):
    monkeypatch.setattr(cgroup_scope, "SYSTEMD_RUN", _script(tmp_path, "systemd-run", "exit 0"))
    monkeypatch.setattr(Memory, "CGROUP_SCOPES", "off")
    assert cgroup_scope.init() is False and cgroup_scope.POLICY_ENV not in os.environ


def test_a_policy_set_by_hand_is_kept(tmp_path, monkeypatch, scope_env):
    monkeypatch.setattr(cgroup_scope, "SYSTEMD_RUN", _script(tmp_path, "systemd-run", "exit 0"))
    monkeypatch.setenv(cgroup_scope.POLICY_ENV, "systemd-run --user --scope -p MemoryMax=3G")
    assert cgroup_scope.init() is True
    assert os.environ[cgroup_scope.POLICY_ENV] == "systemd-run --user --scope -p MemoryMax=3G"


def test_the_slice_usage_counts_for_the_admission_gate(tmp_path, monkeypatch, scope_env):
    d = tmp_path / "slice"
    d.mkdir()
    (d / "memory.current").write_text(str(5 * GB))
    (d / "memory.stat").write_text(f"anon 1\ninactive_file {GB}\n")
    monkeypatch.setattr(cgroup_scope, "slice_dir", lambda: str(d))
    assert cgroup_scope.slice_used_bytes() == 4 * GB
    from server.app.services import memory_monitor as mm
    own = tmp_path / "own"
    own.mkdir()
    (own / "memory.current").write_text(str(2 * GB))
    (own / "memory.stat").write_text("inactive_file 0\n")
    monkeypatch.setattr(mm, "_CG_V2_CURRENT", str(own / "memory.current"))
    monkeypatch.setattr(mm, "_CG_V2_STAT", str(own / "memory.stat"))
    mon = mm.MemoryMonitor()
    mon.cgroup_dir = str(own)  # the server in its own (non-root) cgroup
    assert mon._read_used() == 6 * GB
    mon.cgroup_dir = None  # root cgroup (container): no scopes there
    assert mon._read_used() == 2 * GB


def test_heap_pool_builds_share_one_bound(tmp_path, monkeypatch):
    """6 heap-pool builds asked at once with the bound 4: at most 4 run."""
    monkeypatch.setattr(Heap, "MAX_CONCURRENT_BUILDS", 4)
    running, peak = [0], [0]

    async def fake_run(cmd, log_path, timeout_s=None, env=None, on_start=None):
        running[0] += 1
        peak[0] = max(peak[0], running[0])
        await asyncio.sleep(0.3)
        running[0] -= 1
        return 1, False

    monkeypatch.setattr(build_process, "run", fake_run)
    pool = hp.HeapPool(state_dir=str(tmp_path / "heap_state"), allowed_roots=[str(tmp_path)])
    projects = []
    for i in range(6):
        proj = tmp_path / f"p{i}"
        proj.mkdir()
        (proj / f"T{i}.thy").write_text(f"theory T{i} imports Main begin end\n")
        projects.append(str(proj))

    async def run():
        await asyncio.gather(*(pool.build("g", p, session_name=f"S_t{i}")
                               for i, p in enumerate(projects)), return_exceptions=True)

    asyncio.run(run())
    assert peak[0] == 4


def test_the_build_bound_defaults_to_4():
    assert Heap.MAX_CONCURRENT_BUILDS == 4 or os.getenv("ISABELLE_MAX_CONCURRENT_BUILDS")


def test_a_candidate_cancelled_for_memory_is_not_reported_as_timed_out():
    from server.app.services.session_attempt import attempt_reports
    raw = {"prefix": {"all_ok": True, "settled": True}, "candidates": [
        {"commands": [{"line": 1, "kind": "value", "status": "running"}], "timed_out": True,
         "finished": False, "cancelled": "memory", "elapsed_ms": 21244},
        {"commands": [{"line": 1, "kind": "lemma", "status": "ok"}], "finished": True,
         "elapsed_ms": 4}]}
    hog, light = attempt_reports(raw, 7, ["value ...", "lemma ..."])["candidates"]
    assert hog["cancelled"] == "memory" and hog["report"]["timed_out"] is False
    assert not hog["report"]["success"]
    assert light["cancelled"] is None and light["report"]["success"]


def test_a_step_of_an_imported_file_has_a_larger_limit_and_a_message_with_file_and_line():
    own = {"id": 71, "execs": [1], "line": 3, "kind": "by"}
    imported = {"id": 72, "execs": [2], "line": 12, "kind": "apply", "file": "/p/Base.thy"}
    raw = StepRaw([own, imported])
    sess = FakeSession(raw)
    g = MemoryGuard(types.SimpleNamespace(_lru={0: sess}), 16384, step_limit_s=30,
                    import_step_limit_s=300)
    g.tick(now=1000.0)
    g.tick(now=1030.0)
    assert raw.cancelled_ids == [71]
    assert g.tick(now=1295.0) == []
    g.tick(now=1300.0)
    assert raw.cancelled_ids == [71, 72]
    report = {"commands": [], "imports": [{"file": "/p/Base.thy", "status": "failed", "errors": [
        {"id": 72, "line": 12, "kind": "apply", "text": ""}]}]}
    assert annotate_report(sess, report, started_at=0.0) == "step_timeout"
    text = report["imports"][0]["errors"][0]["text"]
    assert "line 12 of /p/Base.thy" in text and "300 s" in text
    # never below the limit of the open file; off with it
    assert MemoryGuard(None, 1, step_limit_s=600, import_step_limit_s=300).import_step_limit_s == 600
