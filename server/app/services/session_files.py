"""How ``load_document`` updates a session's document without a reset: from the client's text
(``_sync_document``, a diff against the live theory) or from the file on disk together with every
file it imports (``_sync_file``)."""

from __future__ import annotations

import json
import os
import time
from typing import List, Optional

from server.app.core.config import Timeouts
from server.app.core.logging import get_logger
from server.app.errors import SessionError

from .session_reset import reset_for_load
from .theory_parsing import parse_theory_header

logger = get_logger(__name__)


class FileSyncMixin:
    """Part of ``_Isabelle_Session``."""

    def _sync_document(self, text: str, timeout: float):
        """INCREMENTAL fast path of ``load_document`` (Phase B1): the backend
        diffs ``text`` against the live node and submits ONE PIDE replace edit,
        so PIDE re-processes only from the first changed command onward
        (backend ``sync_document``).

        Returns (success, error, output) like ``_step_with_report``, or None
        when the backend's report carries the ``fallback`` marker
        (no begun theory / header changed) — the caller then uses the reset
        path. On success this updates ``last_chunk_report`` and
        ``_loaded_text``, and INVALIDATES all checkpoints: pre-replace
        checkpoints reconstruct text from the insert-only chain and are
        unsound after a replace edit. On budget timeout the backend does NOT
        discard the replace (no single insert to discard) — the partial state
        stays for inspection (LSP-style)."""
        budget_ms = int(max(0.0, timeout) * 1000)
        probe_state = not self._ends_with_theory_end(text)
        start_time = time.time()
        # Backend bounds the work at budget_ms; give the Python call extra grace
        # so the Python side never times out before the backend returns its report.
        report_json = self._call_backend(
            lambda: self.backend.raw.sync_document(text, budget_ms, probe_state),
            timeout=timeout + Timeouts.COMMAND_DEFAULT,
        )
        execution_time = time.time() - start_time
        try:
            report = json.loads(report_json) if report_json else {}
        except (ValueError, TypeError):
            report = {"timed_out": False, "commands": [],
                      "error": "unparseable backend report"}
        if report.get("fallback"):
            logger.info(
                "document sync declined by backend, falling back to reset reason=%s",
                report.get("fallback"),
            )
            return None
        _, success, error_message = self._store_and_interpret_report(
            report_json, execution_time, start_time)
        self._loaded_text = text
        if self.checkpoints:
            logger.info(
                "document sync invalidating %s checkpoint(s) (unsound after a replace edit)",
                len(self.checkpoints),
            )
            self.checkpoints.clear()
        return success, error_message, ""

    def _sync_file(self, path: str, text: str, timeout: float):
        """MULTI-FILE sync (backend ``sync_file``): the file at ``path`` and all it imports
        from source are read from disk into one document, and only what changed is checked
        again. Returns (success, error, output); the report has ``imports`` besides the
        file's own ``commands``. Checkpoints do not survive it, as in ``_sync_document``."""
        start_time = time.time()
        report_json = self._call_backend(
            lambda: self.backend.raw.sync_file(
                path, int(max(0.0, timeout) * 1000), not self._ends_with_theory_end(text)),
            timeout=timeout + Timeouts.COMMAND_DEFAULT,
        )
        _, success, error_message = self._store_and_interpret_report(
            report_json, time.time() - start_time, start_time)
        self._synced_file = path
        self._loaded_text = None  # the disk is the text: never the sync_document path
        self.checkpoints.clear()
        return success, error_message, ""

    def _file_to_sync(self, imports: Optional[List[str]], report: bool, file_path: Optional[str],
                      from_disk: bool) -> Optional[str]:
        """The file ``load_document`` syncs from disk; None for a load of the text itself."""
        if from_disk and not file_path:
            raise SessionError(error="load_document: from_disk needs file_path, the file to read")
        if not report or imports is not None or not file_path:
            return None
        return file_path if from_disk or file_path == self._synced_file else None

    def _refuse_wrong_name(self, text: str, file_path: Optional[str], timeout: float) -> Optional[str]:
        """The error for a file whose header names another theory than the file, as in Isabelle:
        reading ``<name>.thy`` instead would check another file. The session then shows nothing."""
        name = parse_theory_header(text)[0] if file_path else None
        own = os.path.splitext(os.path.basename(file_path or ""))[0]
        if not name or name == own:
            return None
        error = (f"The header of {file_path} says `theory {name}`, but the name of the file asks for "
                 f"`theory {own}`: change the header, or rename the file to {name}.thy. "
                 "Nothing was checked.")
        reset_for_load(self, timeout)
        self._synced_file = self._loaded_text = None
        self._store_and_interpret_report(
            json.dumps({"timed_out": False, "success": False, "commands": [], "error": error}), 0.0, time.time())
        return error
