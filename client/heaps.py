"""Heap pool (verified per-project heaps) and the stateless header parser."""
from __future__ import annotations

from typing import Any

from ._base import HEAP_GROUPS_URL, HEAPS_URL, ClientBase


def _heap_url(task_group: str, project: str, session_name: str | None) -> str:
    return f"{HEAPS_URL}/{task_group}/{project}" + (
        f"?session_name={session_name}" if session_name else "")


class HeapsMixin(ClientBase):
    async def heap_build(
        self, task_group: str, project: str, session_name: str | None = None,
        replace: bool = False,
    ) -> dict[str, Any]:
        """Build/rebuild a verified heap. Answers within a minute with the `state` of the build
        (queued | building | built | failed); the same call again goes on waiting for it.
        `replace`: take the session name from an older heap of the group."""
        payload: dict[str, Any] = {"task_group": task_group, "project": project}
        if session_name is not None:
            payload["session_name"] = session_name
        if replace:
            payload["replace"] = True
        response = await self._request(
            "POST", f"{HEAPS_URL}/build", json_body=payload, timeout=max(self.timeout, 120.0))
        response.raise_for_status()
        return response.json()

    async def heap_cancel(
        self, task_group: str, project: str, session_name: str | None = None,
    ) -> dict[str, Any]:
        """Stop a queued or running heap build."""
        response = await self._request(
            "POST", f"{HEAPS_URL}/cancel", timeout=max(self.timeout, 60.0),
            json_body={"task_group": task_group, "project": project, "session_name": session_name})
        response.raise_for_status()
        return response.json()

    async def heap_delete(
        self, task_group: str, project: str, session_name: str | None = None,
    ) -> dict[str, Any]:
        """Delete a heap of the group that nothing uses (409 names what uses it)."""
        response = await self._request(
            "POST", f"{HEAPS_URL}/delete",
            json_body={"task_group": task_group, "project": project, "session_name": session_name})
        response.raise_for_status()
        return response.json()

    async def list_heaps(self, task_group: str | None = None) -> dict[str, Any]:
        url = f"{HEAPS_URL}?task_group={task_group}" if task_group else HEAPS_URL
        return await self._get_json(url)

    async def list_available_heaps(self) -> dict[str, Any]:
        """Every heap image on disk: base session images (e.g. HOL-Analysis)
        and distribution heaps, plus pool-built ones (origin-tagged)."""
        return await self._get_json(f"{HEAPS_URL}/available")

    async def parse_theory_header(self, text: str) -> dict[str, Any]:
        """The server's canonical theory-header parse (comment-stripped,
        header-anchored) — use this instead of a local regex so all consumers
        share one parser. Session-less endpoint: lives at
        /api/v1/parse_theory_header, NOT under /api/v1/sessions/ (posting there
        matched /sessions/{session_id} and returned 405 — caught by the MCP
        smoke on 2026-09-27)."""
        response = await self._request(
            "POST", "/api/v1/parse_theory_header", json_body={"text": text}
        )
        response.raise_for_status()
        return response.json()

    async def get_heap(
        self, task_group: str, project: str, session_name: str | None = None,
    ) -> dict[str, Any]:
        """Full manifest. The project path follows the group segment verbatim
        (server uses a :path converter): get_heap("alpha", "/tmp/hp1").
        `session_name` is needed when the directory has several heaps."""
        return await self._get_json(_heap_url(task_group, project, session_name))

    async def delete_heap(
        self, task_group: str, project: str, session_name: str | None = None,
    ) -> dict[str, Any]:
        response = await self._request("DELETE", _heap_url(task_group, project, session_name))
        response.raise_for_status()
        return response.json()

    async def list_heap_groups(self) -> dict[str, Any]:
        return await self._get_json(HEAP_GROUPS_URL)

    async def delete_heap_group(self, task_group: str) -> dict[str, Any]:
        response = await self._request("DELETE", f"{HEAP_GROUPS_URL}/{task_group}")
        response.raise_for_status()
        return response.json()

    async def select_image(
        self, imports: list[str], field: str | None, session_dirs: list[str] | None = None,
        *, task_group: str | None = None, heap_session: str | None = None,
    ) -> dict:
        """The server's choice of start image for `imports`: {field, from_source, stale}
        (server/app/services/image_select.py `selection`), and `note`: the warning when theories
        of other sessions will be loaded from source. With `heap_session` nothing is chosen, the
        answer is about that heap. An older server answers {field} only."""
        response = await self._request(
            "POST", "/api/v1/select_field",
            json_body={"imports": imports, "field": field, "session_dirs": session_dirs or [],
                       "task_group": task_group, "heap_session": heap_session},
        )
        response.raise_for_status()
        return response.json()

    async def select_field(
        self, imports: list[str], field: str | None, session_dirs: list[str] | None = None
    ) -> str | None:
        """The image the server picks to start on for `imports` so that theories already built
        into an up-to-date image are not checked again (server/app/services/image_select.py)."""
        return (await self.select_image(imports, field, session_dirs)).get("field")
