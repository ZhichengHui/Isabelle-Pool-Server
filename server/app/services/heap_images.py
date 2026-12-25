"""The heap images on disk: listing, admin deletion, and removal with the last record of a name."""
from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from server.app.core.config import Heap
from server.app.core.input_guards import assert_within, validate_safe_name
from server.app.core.logging import get_logger

from .heap_errors import HeapNotFound, HeapRejected

logger = get_logger(__name__)


class HeapImages:
    """Mixin of HeapPool (`isabelle`, `_entries`)."""

    isabelle: str
    _entries: Dict[Any, Dict[str, Any]]
    _home_user: Optional[Any]
    _home: Optional[Any]

    # ----------------------------------------------------- available images

    def delete_heap_image(self, session: str, platform: Optional[str] = None) -> Dict[str, Any]:
        """Delete a base heap image from the USER heaps dir (admin action).

        Hard boundary: only ISABELLE_HOME_USER is ever touched — distribution
        images (/opt/isabelle, e.g. HOL/Pure) can never be deleted through
        this path. Matching build logs are removed too. Live sessions that
        already loaded the image are unaffected (their heap is in memory).

        Returns {"deleted", "platform", "freed_mb"}; raises HeapNotFound.
        """
        try:
            validate_safe_name(session, "session")
            if platform is not None:
                validate_safe_name(platform, "platform")
        except ValueError as e:
            raise HeapRejected(str(e)) from e
        if session == "log" or platform == "log":
            raise HeapRejected("'log' is not a heap image")
        home = self._isabelle_home_user()
        if home is None:
            raise HeapNotFound("ISABELLE_HOME_USER unavailable")
        heaps = home / "heaps"
        patterns = [f"{platform}/{session}"] if platform else [f"*/{session}"]
        freed = 0
        hit_platform: Optional[str] = None
        for pattern in patterns:
            for img in heaps.glob(pattern):
                if not (img.is_file() or img.is_dir()):
                    continue
                # Containment: the image must be exactly heaps/<platform>/<session>.
                try:
                    assert_within(img, heaps, "heap image")
                except ValueError as e:
                    raise HeapRejected(str(e)) from e
                if img.parent.parent.resolve() != heaps.resolve():
                    continue
                hit_platform = img.parent.name
                if img.is_dir():
                    freed += sum(f.stat().st_size for f in img.rglob("*") if f.is_file())
                    shutil.rmtree(img, ignore_errors=True)
                else:
                    freed += img.stat().st_size
                    img.unlink(missing_ok=True)
                for logf in heaps.glob(f"{img.parent.name}/log/{session}.*"):
                    logf.unlink(missing_ok=True)
        if hit_platform is None:
            raise HeapNotFound(f"no user heap image for session {session!r}")
        logger.info("deleted user heap image %s (%s), freed %.1f MB",
                    session, hit_platform, freed / (1024 * 1024))
        return {
            "deleted": session,
            "platform": hit_platform,
            "freed_mb": round(freed / (1024 * 1024), 1),
        }

    # ---------------------------------------------------------- deletion

    def _isabelle_home_user(self) -> Optional[Path]:
        """ISABELLE_HOME_USER (e.g. /root/.isabelle/Isabelle2026), resolved
        lazily via `isabelle getenv` and cached. None on failure (GC skipped)."""
        if self._home_user is None:
            try:
                out = subprocess.run(
                    [self.isabelle, "getenv", "-b", "ISABELLE_HOME_USER"],
                    capture_output=True, text=True, timeout=30,
                )
                value = out.stdout.strip()
                self._home_user = Path(value) if value else False
            except Exception:
                logger.exception("failed to resolve ISABELLE_HOME_USER; heap image GC disabled")
                self._home_user = False
        return self._home_user or None

    def _isabelle_home(self) -> Optional[Path]:
        """ISABELLE_HOME (the distribution root), same lazy resolution."""
        if self._home is None:
            try:
                out = subprocess.run(
                    [self.isabelle, "getenv", "-b", "ISABELLE_HOME"],
                    capture_output=True, text=True, timeout=30,
                )
                value = out.stdout.strip()
                self._home = Path(value) if value else False
            except Exception:
                logger.exception("failed to resolve ISABELLE_HOME; distribution heaps hidden")
                self._home = False
        return self._home or None

    # ----------------------------------------------------- available images

    def list_available_heaps(self) -> List[Dict[str, Any]]:
        """Every heap image on disk, for the admin surface.

        Base session images (user-built, e.g. HOL-Analysis, and distribution
        ones) live as single files at ``<home>/heaps/<platform>/<session>``;
        pool-built images live in the same layout and are tagged ``pool`` via
        the registry so the admin can tell them apart. A session present in
        both homes is listed per location (Isabelle's resolution order is
        user home first).
        """
        pool_sessions = {e.get("session_name") for e in self._entries.values()}
        found: List[Dict[str, Any]] = []
        for home, origin in (
            (self._isabelle_home_user(), "user"),
            (self._isabelle_home(), "distribution"),
        ):
            if home is None:
                continue
            heaps = home / "heaps"
            if not heaps.is_dir():
                continue
            for platform_dir in sorted(heaps.iterdir()):
                if not platform_dir.is_dir() or platform_dir.name == "log":
                    continue
                for img in sorted(platform_dir.iterdir()):
                    if img.name == "log":
                        continue
                    if img.is_file():
                        size = img.stat().st_size
                    elif img.is_dir():
                        size = sum(
                            f.stat().st_size for f in img.rglob("*") if f.is_file()
                        )
                    else:
                        continue
                    session = img.name
                    found.append(
                        {
                            "session": session,
                            "platform": platform_dir.name,
                            "size_mb": round(size / (1024 * 1024), 1),
                            "modified": time.strftime(
                                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(img.stat().st_mtime)
                            ),
                            "origin": "pool" if session in pool_sessions else origin,
                            "path": str(img),
                        }
                    )
        return found

    def _gc_heap_image(self, session_name: str) -> None:
        """Remove the on-disk heap image + build logs for session_name, but only
        when no remaining pool entry references it (two groups can share a
        session name). Distribution/session heaps (HOL etc.) are never matched
        because they are never pool entries."""
        if not Heap.GC_IMAGES:
            return
        if any(e.get("session_name") == session_name for e in self._entries.values()):
            logger.info("heap image %s still referenced by another entry — kept", session_name)
            return
        home = self._isabelle_home_user()
        if home is None:
            return
        heaps = home / "heaps"
        for img in heaps.glob(f"*/{session_name}"):
            # Poly/ML heap images are single FILES at heaps/<platform>/<session>
            # (older layouts may use a directory — handle both).
            if img.is_dir():
                shutil.rmtree(img, ignore_errors=True)
                logger.info("GC'd heap image dir %s", img)
            elif img.is_file():
                img.unlink(missing_ok=True)
                logger.info("GC'd heap image %s", img)
        for logf in heaps.glob(f"*/log/{session_name}.*"):
            logf.unlink(missing_ok=True)
