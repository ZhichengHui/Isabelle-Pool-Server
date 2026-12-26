"""The hint for files checked from source again without a change: when it comes and what it says."""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

from server.app.services import heap_hint, source_checks
from server.app.services.source_checks import MIN_CHECKS, MIN_SECONDS, SourceChecks
from tests.heap_fakes import fake_isabelle, write_image

LONG = [[0, int(MIN_SECONDS * 1000)]]


def _file(path, theory="Draft.A", digest="d", new=True, clean=True, imports=(), busy=LONG):
    return {"file": str(path), "theory": theory, "digest": digest, "new": new, "clean": clean,
            "imports": [str(i) for i in imports], "busy": busy}


def _times(checks, *files, n=MIN_CHECKS, heap=""):
    return [checks.record(files, heap) for _ in range(n)]


def test_the_hint_comes_with_the_nth_check_and_with_every_later_one():
    found = _times(SourceChecks(), _file("/p/A.thy"), n=MIN_CHECKS + 1)
    assert found[:MIN_CHECKS - 1] == [None] * (MIN_CHECKS - 1)
    assert [f.files[0]["checks"] for f in found[MIN_CHECKS - 1:]] == [MIN_CHECKS, MIN_CHECKS + 1]
    assert found[-1].seconds == MIN_SECONDS


def test_a_check_that_was_counted_gives_no_second_hint():
    checks = SourceChecks()
    _times(checks, _file("/p/A.thy"))
    assert checks.record([_file("/p/A.thy", new=False)]) is None


def test_a_changed_file_starts_again():
    checks = SourceChecks()
    _times(checks, _file("/p/A.thy"))
    found = _times(checks, _file("/p/A.thy", digest="other"))
    assert found[:-1] == [None] * (MIN_CHECKS - 1) and found[-1].files[0]["checks"] == MIN_CHECKS


def test_short_checks_and_parallel_time_do_not_add_up():
    half = int(MIN_SECONDS * 500)
    parallel = [_file("/p/A.thy", busy=[[0, half]]), _file("/p/B.thy", busy=[[0, half]])]
    assert _times(SourceChecks(), *parallel) == [None] * MIN_CHECKS
    in_a_row = [_file("/p/A.thy", busy=[[0, half]]), _file("/p/B.thy", busy=[[half, 2 * half]])]
    assert _times(SourceChecks(), *in_a_row)[-1].seconds == MIN_SECONDS


def test_files_no_heap_can_be_built_from_are_left_out():
    files = [_file("/p/A.thy", clean=False), _file("/p/B.thy", imports=["/p/A.thy"]), _file("/p/C.thy")]
    assert [f["file"] for f in _times(SourceChecks(), *files)[-1].files] == ["/p/C.thy"]


def test_another_heap_is_counted_for_itself():
    checks = SourceChecks()
    _times(checks, _file("/p/A.thy"), n=MIN_CHECKS - 1, heap="one")
    assert checks.record([_file("/p/A.thy")], "two") is None
    assert checks.record([_file("/p/A.thy")], "one") is not None


# ------------------------------------------------------------------ the text


class _Pool:
    def __init__(self, *entries):
        self.entries = list(entries)

    def list(self, group):
        return [e for e in self.entries if e["task_group"] == group]


@pytest.fixture
def project(tmp_path, monkeypatch):
    fake_isabelle(monkeypatch, tmp_path)
    for name in ("A", "B", "Top"):
        (tmp_path / f"{name}.thy").write_text(f"theory {name} imports Main begin end")
    return tmp_path


def _entry(root, name, files, group="g", **more):
    return {"task_group": group, "project": str(root), "root_dir": str(root), "session_name": name,
            "status": "ready", "root_text": (root / "ROOT").read_text(), **more,
            "theory_files": [{"path": str(f), "theory": f"{name}.{f.stem}", "sha1":
                              hashlib.sha1(f.read_bytes()).hexdigest()} for f in files]}


def _hint(project, pool, field="HOL", theory="Draft.", dirs=()):
    a, b, top = (project / f"{n}.thy" for n in ("A", "B", "Top"))
    files = [_file(a, theory + "A"), _file(b, theory + "B", imports=[a])]
    listed = {"files": files, "imports": [str(b)]}
    session = SimpleNamespace(field=field, task_group="g", session_dirs=list(dirs))
    return heap_hint.text(_times(SourceChecks(), *files)[-1], listed, str(top), session, pool)


def _heap(project, name="H"):
    root = project / "heap"
    root.mkdir(exist_ok=True)
    (root / "ROOT").write_text(f'session {name} = HOL +\n  directories "{project}"\n  theories B\n')
    files = [project / "A.thy", project / "B.thy"]
    write_image(project / "fake_heaps", name, files)
    return _entry(root, name, files)


def test_a_heap_that_has_the_files_is_named_with_the_call(project):
    text = _hint(project, _Pool(_heap(project)))
    nth = {2: "2nd", 3: "3rd"}[MIN_CHECKS]
    assert f"{project}/A.thy ({nth} time), {project}/B.thy ({nth} time). This took 60 s" in text
    assert (f"Call isabelle_open(file_path='{project}/Top.thy', task_group='g', heap_session='H')") in text
    assert f'in {project}/Top.thy import "H.B" for B' in text and "build" not in text


def test_imports_that_name_the_heap_already_need_no_change(project):
    text = _hint(project, _Pool(_heap(project)), theory="H.")
    assert text.endswith("heap_session='H').")


def test_a_file_that_is_open_on_the_heap_is_told_only_its_imports(project):
    text = _hint(project, _Pool(_heap(project)), field="H")
    assert "isabelle_open(" not in text and '"H.B" for B' in text


def test_a_heap_of_another_group_or_with_old_text_does_not_count(project):
    entry = _heap(project)
    assert "No heap of task group g contains them" in _hint(project, _Pool({**entry, "task_group": "x"}))
    (project / "A.thy").write_text("theory A imports Main begin lemma True by simp end")
    text = _hint(project, _Pool(entry))
    # it holds older versions of just these files: the same heap is built again
    assert f"To build one, call isabelle_build_heap(task_group='g', project='{project}/heap', session_name='H')" in text


def test_without_a_heap_the_root_and_the_build_are_given(project):
    text = _hint(project, _Pool())
    name = text.split("session ")[1].split(" ")[0]
    assert (f"write {project}/{name}/ROOT with\nsession {name} = \"HOL\" +\n  directories \"{project}\"\n"
            f"  theories \"B\"\nthen call isabelle_build_heap(task_group='g', project='{project}/{name}', "
            f"session_name='{name}'). When it is built, call isabelle_open(") in text
    assert text == _hint(project, _Pool())  # the same name again: the call joins its own build


def test_a_file_on_the_agents_own_heap_adds_to_that_heap(project):
    root = project / "own"
    root.mkdir()
    (root / "ROOT").write_text("session Own = HOL +\n  theories X\n")
    (root / "X.thy").write_text("theory X imports Main begin end")
    text = _hint(project, _Pool(_entry(root, "Own", [root / "X.thy"])), field="Own")
    assert (f"add to the entry of session Own in {root}/ROOT\n  directories \"{project}\"\n  theories \"B\"\n"
            f"then call isabelle_build_heap(task_group='g', project='{root}', session_name='Own')") in text


def test_a_session_of_the_project_with_just_these_files_is_built_as_it_is(project):
    lib = project / "lib"
    lib.mkdir()
    (lib / "ROOT").write_text("session Lib = HOL +\n  theories A B\n")
    a, b = lib / "A.thy", lib / "B.thy"
    files = [_file(a, "Lib.A"), _file(b, "Lib.B", imports=[a])]
    found = _times(SourceChecks(), *files)[-1]
    session = SimpleNamespace(field="HOL", task_group="g", session_dirs=[str(lib)])
    text = heap_hint.text(found, {"files": files, "imports": [str(b)]}, str(project / "Top.thy"), session, _Pool())
    assert (f"To build one, call isabelle_build_heap(task_group='g', project='{lib}', session_name='Lib'). "
            f"When it is built, call isabelle_open(file_path='{project}/Top.thy', task_group='g', "
            "heap_session='Lib').") in text


def test_theories_of_libraries_come_with_their_session(project):
    files = [_file("/lib/Multiset.thy", "HOL-Library.Multiset")]
    found = _times(SourceChecks(), *files)[-1]
    session = SimpleNamespace(field="HOL", task_group="g", session_dirs=[])
    text = heap_hint.text(found, {"files": files, "imports": ["/lib/Multiset.thy"]},
                          str(project / "Top.thy"), session, _Pool())
    assert '  sessions "HOL-Library"\n  theories "HOL-Library.Multiset"\n' in text
    assert "import " not in text.split("When it is built")[1]


def test_a_backend_without_the_list_gives_no_hint_and_no_error(monkeypatch):
    def session(answer):
        raw = SimpleNamespace(source_checks=lambda: answer) if answer is not None else SimpleNamespace()
        return SimpleNamespace(backend=SimpleNamespace(raw=raw), _call_backend=lambda f, timeout: f())

    monkeypatch.setattr(source_checks, "_checks", SourceChecks())
    monkeypatch.setattr(heap_hint, "text", lambda *a: "HINT")
    answer = json.dumps({"files": [_file("/p/A.thy")], "imports": ["/p/A.thy"]})
    assert [source_checks.after_check(session(a), None, "/p/T.thy") for a in (None, "", *[answer] * MIN_CHECKS)] == [
        None] * (MIN_CHECKS + 1) + ["HINT"]
