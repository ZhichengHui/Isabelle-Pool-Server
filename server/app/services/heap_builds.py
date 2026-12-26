"""Heap builds as background tasks of the server.

A build takes minutes to hours, so no request lasts as long as one: `start_build` returns at once,
`wait` waits a while, and a further build request for the same (group, directory, session) joins the
running build. A result nobody has seen yet is handed out instead of building the same text again."""
from __future__ import annotations

import asyncio
import shlex
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from server.app.core import metrics
from server.app.core.config import Heap
from server.app.core.logging import get_logger

from . import build_process, heap_build_log, heap_freshness
from .heap_errors import HeapBuildFailed, HeapBuildInProgress, HeapNameTaken, HeapNotFound
from .heap_files import parents, size_mb
from .heap_sources import session_files

logger = get_logger(__name__)

QUEUED, BUILDING, READY, STALE, FAILED = "queued", "building", "ready", "stale", "failed"
ACTIVE = (QUEUED, BUILDING)
# Isabelle's option for a command prefix of the ML process: a script that leaves out one slow step for small heaps.
UNSHARED = "process_policy=bash " + shlex.quote(str(Path(__file__).with_name("poly_unshared.sh")))
Key = Tuple[str, str, str]  # task group, project directory, session name


def key_of(entry: Dict[str, Any]) -> Key:
    return (entry["task_group"], entry["project"], entry["session_name"])


def call(tool: str, entry: Dict[str, Any], **more: Any) -> str:
    """The exact call of an MCP tool on this heap."""
    args = {"task_group": entry["task_group"], "project": entry["project"],
            "session_name": entry["session_name"], **more}
    return f"{tool}({', '.join(f'{k}={v!r}' for k, v in args.items())})"


@dataclass
class Build:
    entry: Dict[str, Any]
    before: Optional[Dict[str, Any]]  # the entry this build replaces
    sources: Dict[str, Optional[str]]  # the project's files when the build was asked for
    log_path: Path
    queued_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    task: Optional["asyncio.Task[None]"] = None
    seen: bool = False  # a caller got the result

    @property
    def active(self) -> bool:
        return self.task is not None and not self.task.done()


class HeapBuilds:
    """Mixin of HeapPool: the builds since the server started, by key."""

    isabelle: str
    state_dir: Path
    _entries: Dict[Key, Dict[str, Any]]
    _builds: Dict[Key, Build]

    # ------------------------------------------------------------ start, wait, cancel

    def pending(self, task_group: str, project: str,
                session_name: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """The build a request for this heap joins: a running one, or a finished one whose result
        nobody has seen and whose sources are unchanged. None: a new build is needed."""
        builds = [b for k, b in self._builds.items() if k[:2] == (task_group, project)
                  and session_name in (None, k[2]) and (b.active or not b.seen)]
        builds.sort(key=lambda b: (b.active, b.queued_at))
        if not builds:
            return None
        build = builds[-1]
        if not build.active and heap_freshness.differences(build.sources, Path(project)):
            return None
        return build.entry

    async def start_build(
        self, task_group: str, project: str, session_name: Optional[str] = None,
        built_by: Optional[str] = None, replace: bool = False,
    ) -> Dict[str, Any]:
        """Start the build of a heap in the background, or join the running one."""
        root_dir, name, root_text, sources = await asyncio.to_thread(
            self._prepare_build, task_group, project, session_name)
        key = (task_group, project, name)
        running = self._builds.get(key)
        if running is not None and running.active:
            return running.entry
        for session in (name, *parents(root_text, name)):  # the build makes the images of all these
            self._claim_name((task_group, project, session), replace)
        before = self._entries.get(key)
        entry: Dict[str, Any] = {
            "task_group": task_group, "project": project, "session_name": name,
            "root_dir": root_dir, "root_text": root_text, "fingerprint": "",
            # until the build has its own: whose image is on disk
            "theory_files": (before or {}).get("theory_files") or [],
            "status": QUEUED, "error": None, "build_log_tail": "", "built_at": None,
            "ended_at": None, "elapsed_s": None, "built_by": built_by,
        }
        await asyncio.to_thread(self._require_space, entry, before)  # type: ignore[attr-defined]
        running = self._builds.get(key)
        if running is not None and running.active:  # another request started it meanwhile
            return running.entry
        build = Build(entry, before, sources,
                      self.state_dir / "_logs" / f"{task_group}-{name}.log")
        self._builds[key], self._entries[key] = build, entry
        self._persist(entry)
        build.task = asyncio.create_task(self._run_build(build))
        logger.info("heap build queued group=%s project=%s session=%s", *key)
        return entry

    async def wait(self, entry: Dict[str, Any], seconds: Optional[float]) -> bool:
        """Wait for the build of `entry`, at most `seconds`; True when it has ended."""
        build = self._builds.get(key_of(entry))
        if build is None or build.task is None:
            return True
        done, _ = await asyncio.wait({build.task}, timeout=seconds)
        build.seen = build.seen or bool(done)
        return bool(done)

    async def build(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        """Build a heap and wait for the end; HeapBuildFailed when it fails."""
        entry = await self.start_build(*args, **kwargs)
        await self.wait(entry, None)
        if entry["status"] == FAILED:
            raise HeapBuildFailed(entry["error"])
        return entry

    async def cancel_build(self, task_group: str, project: str,
                           session_name: Optional[str] = None) -> Dict[str, Any]:
        """Stop a queued or running build with all its processes."""
        found = [b for k, b in self._builds.items() if b.active and k[:2] == (task_group, project)
                 and session_name in (None, k[2])]
        if not found:
            others = [call("isabelle_cancel_build", b.entry)
                      for k, b in self._builds.items() if b.active and k[0] == task_group]
            raise HeapNotFound(
                f"no build is queued or running for group {task_group!r}, directory {project}"
                + (f", session {session_name}" if session_name else "")
                + ("; running builds of this group: " + "; ".join(others) if others else ""))
        if len(found) > 1:
            raise HeapBuildInProgress("several builds of this directory are running, name one: "
                                      + "; ".join(call("isabelle_cancel_build", b.entry) for b in found))
        await self._stop(found[0])
        return found[0].entry

    async def _stop(self, build: Build) -> None:
        assert build.task is not None
        build.task.cancel()
        await asyncio.wait({build.task})
        if build.entry["status"] in ACTIVE:  # cancelled before the task ran at all
            self._cancelled(build)
        build.seen = True

    async def stop_builds(self) -> None:
        """End every build (server shutdown)."""
        await asyncio.gather(*(self._stop(b) for b in list(self._builds.values()) if b.active))

    # ------------------------------------------------------------ the build itself

    def _claim_name(self, key: Key, replace: bool) -> None:
        """There is one image file per session name on the server: refuse a name whose image belongs
        to another heap, unless it is an older heap of the same group that is to be replaced."""
        group, project, name = key
        for other_key, other in list(self._entries.items()):
            if other_key == key or other["session_name"] != name:
                continue
            build = self._builds.get(other_key)
            active = build is not None and build.active
            if not active and Path(other["project"]).is_dir() and not heap_freshness.owns_image(other):
                continue  # its image was replaced or never built: the name is free
            if not active and (replace and other["task_group"] == group
                               or not Path(other["project"]).is_dir()):
                self._drop(other_key)
                continue
            where = f"group {other['task_group']!r}, directory {other['project']}"
            rename = ("Or take another name: "
                      + ("rename the session in ROOT and pass it as session_name."
                         if (Path(project) / "ROOT").is_file() else "pass another session_name."))
            if active:
                now = f"is being built now ({where}). " + (
                    f"Stop that build first: {call('isabelle_cancel_build', other)}. "
                    if other["task_group"] == group else "")
            elif other["task_group"] == group:
                mine = {"task_group": group, "project": project, "session_name": name}
                now = (f"belongs to an older heap of yours ({where}). To replace that heap: "
                       f"{call('isabelle_build_heap', mine, replace=True)}. ")
            else:
                now, rename = f"belongs to a heap of {where}. ", rename.replace("Or take", "Take")
            raise HeapNameTaken(f"The session name {name!r} {now}A server has one image per session "
                                f"name. {rename}")

    async def _run_build(self, build: Build) -> None:
        entry = build.entry
        log = ""
        try:
            async with build_process.build_slots():
                build.started_at = time.time()
                entry["status"] = BUILDING
                self._persist(entry)
                build.log_path.unlink(missing_ok=True)
                rc, timed_out = await build_process.run(
                    [self.isabelle, "build", "-b", "-v", "-o", "process_output_tail=0",
                     "-o", UNSHARED, "-d", entry["root_dir"], entry["session_name"]],
                    build.log_path, timeout_s=Heap.BUILD_TIMEOUT_S)
            log = await asyncio.to_thread(build_process.tail, build.log_path, None)
            if timed_out:
                error: Optional[str] = (
                    f"stopped at the server's time limit for builds, {Heap.BUILD_TIMEOUT_S:.0f} s "
                    f"(ISABELLE_HEAP_POOL_BUILD_TIMEOUT_S); it worked on theory "
                    f"{heap_build_log.theory(log)}\n" + heap_build_log.failure(log, rc, str(build.log_path)))
            elif rc != 0:
                error = heap_build_log.failure(log, rc, str(build.log_path))
            else:
                entry["theory_files"] = await asyncio.to_thread(
                    session_files, entry["session_name"], Path(entry["project"]), [])
                error = None if entry["theory_files"] else (
                    "isabelle build succeeded, but the build database of the heap cannot be read")
        except asyncio.CancelledError:
            self._cancelled(build)
            return
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.exception("heap build of %s", key_of(entry))
            error = f"isabelle build could not be run: {type(e).__name__}: {e}"
        error = await asyncio.to_thread(self._after_build, build, log, error)  # type: ignore[attr-defined]
        self._finish_build(build, log, error)

    def _cancelled(self, build: Build) -> None:
        if build.started_at is None and build.before is not None:
            self._entries[key_of(build.entry)] = build.before  # never started: the old heap stands
            self._persist(build.before)
        log = build_process.tail(build.log_path, None) if build.started_at else ""
        error = f"cancelled after {heap_freshness.seconds_since(build.queued_at)} s"
        if build.started_at:
            self._after_build(build, log, error)  # type: ignore[attr-defined]
        self._finish_build(build, log, error)

    def _finish_build(self, build: Build, log: str, error: Optional[str]) -> None:
        entry, now = build.entry, time.time()
        elapsed = now - (build.started_at or now)
        entry.update(status=FAILED if error else READY, error=error, ended_at=now,
                     built_at=None if error else now, elapsed_s=round(elapsed, 1),
                     build_log_tail=heap_build_log.tail(log))
        if self._entries.get(key_of(entry)) is entry:
            self._persist(entry)
        if build.started_at:
            metrics.heap_build_seconds.labels(entry["task_group"]).observe(elapsed)
        logger.info("heap build %s group=%s project=%s session=%s elapsed=%.1fs",
                    entry["status"], *key_of(entry), elapsed)

    # ------------------------------------------------------------ report

    def view(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        """`entry` as it is now: the live log of a running build, and for a built heap whether it
        is still up to date. `state` is queued | building | built | stale | failed."""
        build = self._builds.get(key_of(entry))
        out = {**entry, "state": entry["status"], "time_limit_s": Heap.BUILD_TIMEOUT_S,
               "size_mb": 0.0 if self._foreign(entry) else size_mb(entry["session_name"])}  # type: ignore[attr-defined]
        again = call("isabelle_build_heap", entry)
        if build is not None and build.active and build.entry is entry:
            return self._view_active(out, build, again)
        if entry["status"] == FAILED:
            ago = heap_freshness.seconds_since(entry.get("ended_at"))
            when = f" This is the result of the build that ended {ago} s ago." if ago is not None else ""
            out["error"] = entry["error"] = entry.get("error") or entry.get("build_log_tail")
            out["message"] = f"The build failed, see `error`.{when} To build again: {again}"
            return out
        reason = heap_freshness.check(entry)
        entry["status"] = STALE if reason else READY
        out.update(entry, state="stale" if reason else "built")
        left_out = heap_freshness.without_proof(entry)
        note = (f" But something in it has no proof ({left_out}), so no file on it becomes `clean`: "
                f"repair that and build again: {again}." if left_out else "")
        out["message"] = (
            f"Not usable: {reason}. Undo the change or build again: {again}" if reason else
            f"Built.{note} Open files on it with isabelle_open(file_path=..., "
            f"task_group={entry['task_group']!r}, heap_session={entry['session_name']!r})")
        return out

    def _view_active(self, out: Dict[str, Any], build: Build, again: str) -> Dict[str, Any]:
        log = build_process.tail(build.log_path, None) if build.started_at else ""
        out["elapsed_s"] = heap_freshness.seconds_since(build.started_at or build.queued_at)
        out["build_log_tail"] = heap_build_log.tail(log)
        out["theory"] = heap_build_log.theory(log)
        if build.started_at:
            command = heap_build_log.running(log)
            theory = f"; it works on theory {out['theory']}" if out["theory"] else ""
            text = (f"Building for {out['elapsed_s']} s{theory}"
                    + (f", {command}. " if command else ". ") +
                    f"The server stops a build after {Heap.BUILD_TIMEOUT_S:.0f} s.")
        else:
            running: List[str] = [f"{b.entry['session_name']} of group {b.entry['task_group']!r}"
                                  for b in self._builds.values() if b.active and b.started_at]
            text = (f"Queued for {out['elapsed_s']} s: the server runs at most "
                    f"{Heap.MAX_CONCURRENT_BUILDS} heap builds at once, now {', '.join(running)}.")
        out["changed_files"] = heap_freshness.differences(build.sources, Path(out["project"]))
        if out["changed_files"]:
            text += (" Files changed after this build was asked for (`changed_files`): if they belong "
                     "to the heap, cancel the build and start it again.")
        out["message"] = (f"{text} Go on with other work and call this again later (the build is not started again): {again}. "
                          f"To stop it: {call('isabelle_cancel_build', out)}")
        return out
