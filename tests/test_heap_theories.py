"""services/heap_sources.py: the theories of a built heap come from its build database, never from
the .thy files that lie in the project directory (P1 c of the 2026-12 agent runs)."""
import hashlib

import pytest

from server.app.api.v1.routes import sessions as routes
from server.app.api.v1.schemas.session_dirs import SessionAcquireWithDirsRequest
from server.app.services import heap_sources, image_select
from tests.test_image_select import _image


@pytest.fixture
def heap(tmp_path, monkeypatch):
    """Heap H of `proj`: H.A lies in the project, H.Out outside it; Draft.thy is in no session."""
    plat = tmp_path / "heaps" / "polyml-5.9.2_x86_64_32-linux"
    (plat / "log").mkdir(parents=True)
    monkeypatch.setattr(image_select, "_env", {
        "ISABELLE_HEAPS": str(tmp_path / "heaps"), "ISABELLE_HEAPS_SYSTEM": "",
        "ML_SYSTEM": "polyml-5.9.2", "USER_HOME": str(tmp_path)})
    proj = tmp_path / "proj"
    (tmp_path / "other").mkdir()
    proj.mkdir()
    files = [proj / "A.thy", tmp_path / "other" / "Out.thy", proj / "Draft.thy"]
    for f in files:
        f.write_text(f"theory {f.stem} imports Main begin end")
    _image(plat, "H", ["H.A", "H.Out"], ["Pure", "HOL"],
           [str(files[0]), "~/other/Out.thy", str(proj / "A.ML")])
    return proj, files


def test_theories_come_from_the_build_database(heap):
    proj, files = heap
    got = heap_sources.heap_theories("H")
    assert [(t["theory"], t["path"], t["sha1"]) for t in got] == [
        ("H.A", str(files[0]), "sha"), ("H.Out", str(files[1]), "sha")]
    entry = heap_sources.session_files("H", proj, heap_sources.scan_sources(proj))
    assert [f["theory"] for f in entry] == ["H.A", "H.Out"]  # not Draft, but the outside theory
    assert entry[0]["sha256"] == hashlib.sha256(files[0].read_bytes()).hexdigest()


def test_no_theories_without_a_build_database(heap):
    assert heap_sources.heap_theories("NoSuchHeap") is None


class _Pool:
    def __init__(self, proj):
        self.entry = {"session_name": "H", "root_dir": str(proj), "fingerprint": "f",
                      "theory_files": [{"path": str(proj / n)} for n in ("A.thy", "Draft.thy")]}

    def resolve_for_session(self, *_):
        return self.entry


@pytest.mark.parametrize("sent,expected", [
    ({}, ["H.A", "H.Out"]),              # no list: all theories the heap has, never the draft
    ({"theories": []}, None),            # "none": the document's own header brings them
    ({"theories": ["H.A"]}, ["H.A"]),
])
def test_a_session_imports_only_what_the_heap_has_or_the_client_names(heap, sent, expected):
    request = SessionAcquireWithDirsRequest(heap_session="H", task_group="g", **sent)
    assert routes._session_inputs(request, _Pool(heap[0]))[0] == expected
