"""The disk space of heaps: size, room for a build, what a failed build leaves, deletion by the group."""
from __future__ import annotations

import asyncio

import pytest

from server.app.services import heap_disk, heap_files
from server.app.services.heap_pool import HeapInUse, HeapNoSpace, HeapNotFound, HeapPool
from tests.heap_fakes import PLATFORM, fake_isabelle, write_image

MB = 1024 * 1024


@pytest.fixture
def pool(tmp_path, monkeypatch):
    fake_isabelle(monkeypatch, tmp_path)
    return HeapPool(state_dir=str(tmp_path / "state"), allowed_roots=[str(tmp_path)])


def _project(tmp_path, name, root=None):
    proj = tmp_path / name
    proj.mkdir(exist_ok=True)
    (proj / f"T{name}.thy").write_text(f"theory T{name} imports Main begin\nend\n")
    (proj / "ROOT").write_text(root or f"session {name} = HOL +\n  theories\n    T{name}\n")
    return proj


def _built(pool, tmp_path, name, group="g"):
    proj = _project(tmp_path, name)
    asyncio.run(pool.build(group, str(proj)))
    return str(proj)


def _image(tmp_path, name):
    return tmp_path / "fake_heaps" / PLATFORM / name


def _disk(monkeypatch, *free):
    left = list(free)
    monkeypatch.setattr(heap_disk, "disk", lambda: {
        "free_mb": left.pop(0) if len(left) > 1 else left[0], "total_mb": 2000.0})


def test_the_size_counts_image_database_and_logs_of_this_name_only(pool, tmp_path):
    _built(pool, tmp_path, "H")
    log = _image(tmp_path, "log")
    db = (log / "H.db").stat().st_size
    _image(tmp_path, "H").write_bytes(b"x" * MB)
    (log / "H.gz").write_bytes(b"x" * MB)
    (log / "H.More.db").write_bytes(b"x" * MB)  # of a session H.More
    assert heap_files.size_mb("H") == round(2 + db / MB, 1)
    assert pool.view(pool.list("g")[0])["size_mb"] == heap_files.size_mb("H")
    assert heap_files.disk()["free_mb"] > 0


def test_a_group_deletes_its_heap_with_all_its_files(pool, tmp_path):
    proj = _built(pool, tmp_path, "H")
    other = _image(tmp_path, "log") / "H.More.db"
    other.write_bytes(b"x")
    out = pool.delete_unused("g", proj)
    assert out["deleted"] == "H" and heap_files.heap_files("H") == [] and other.exists()
    assert pool.list("g") == []
    with pytest.raises(HeapNotFound):
        pool.delete_unused("g", proj)


def test_another_groups_heap_and_a_library_are_never_deleted(pool, tmp_path):
    proj = _built(pool, tmp_path, "H")
    with pytest.raises(HeapNotFound, match="Heaps of this group: none"):
        pool.delete_unused("x", proj)
    lib = _project(tmp_path, "Lib")  # built by hand over the name: not this heap any more
    write_image(tmp_path / "fake_heaps", "H", [lib / "TLib.thy"])
    pool.delete_unused("g", proj)
    assert _image(tmp_path, "H").exists() and pool.list("g") == []


def test_a_heap_in_use_is_kept_and_its_users_are_named(pool, tmp_path):
    proj, top = _built(pool, tmp_path, "H"), _built(pool, tmp_path, "Top")
    write_image(tmp_path / "fake_heaps", "Top", [tmp_path / "Top" / "TTop.thy"], inputs=("Pure", "HOL", "H"))
    with pytest.raises(HeapInUse) as e:
        pool.delete_unused("g", proj)
    assert "the heap Top, which is built on it" in str(e.value)
    assert f"isabelle_delete_heap(task_group='g', project='{top}', session_name='Top')" in str(e.value)
    pool.open_sessions = lambda: [
        {"field": "Top", "label": "/p/F.thy", "leased": True}, {"field": "HOL", "label": "/p/G.thy", "leased": True},
        {"field": "H", "label": "/p/Old.thy", "leased": False}]
    with pytest.raises(HeapInUse) as e:
        pool.delete_unused("g", proj)
    assert "isabelle_close(file_path='/p/F.thy', destroy=True)" in str(e.value)
    assert "G.thy" not in str(e.value) and "Old.thy" not in str(e.value)
    assert _image(tmp_path, "H").exists() and len(pool.list("g")) == 2


def test_a_build_without_room_is_refused_before_it_starts(pool, tmp_path, monkeypatch):
    old = _built(pool, tmp_path, "Old")
    _built(pool, tmp_path, "Foreign", "other")
    commands = fake_isabelle(monkeypatch, tmp_path)
    _image(tmp_path, "Old").write_bytes(b"x" * MB)
    _disk(monkeypatch, 20.0)
    new = _project(tmp_path, "New")
    with pytest.raises(HeapNoSpace) as e:
        asyncio.run(pool.build("g", str(new)))
    assert "20 MB are free" in str(e.value) and "Foreign" not in str(e.value)
    assert f"isabelle_delete_heap(task_group='g', project='{old}', session_name='Old')" in str(e.value)
    assert commands == [] and [x["session_name"] for x in pool.list("g")] == ["Old"]


def test_a_rebuild_counts_the_space_of_the_old_image(pool, tmp_path, monkeypatch):
    proj = _built(pool, tmp_path, "H")
    _image(tmp_path, "H").write_bytes(b"x" * (heap_disk.MIN_FREE_MB * MB))
    _disk(monkeypatch, 10.0)
    assert asyncio.run(pool.build("g", proj))["status"] == "ready"


def test_a_build_that_fills_the_disk_leaves_nothing_and_says_what_could_go(pool, tmp_path, monkeypatch):
    _built(pool, tmp_path, "Old")
    _image(tmp_path, "Old").write_bytes(b"x" * MB)
    fake_isabelle(monkeypatch, tmp_path, returncode=1, out=b"Building New ...\n*** No space left on device\n")
    new = _project(tmp_path, "New")
    started = heap_disk.HeapDisk._require_space

    def partly_written(self, entry, before):
        started(self, entry, before)
        write_image(tmp_path / "fake_heaps", "New", [new / "TNew.thy"])

    monkeypatch.setattr(HeapPool, "_require_space", partly_written)
    _disk(monkeypatch, 100.0)
    entry = asyncio.run(_start_and_wait(pool, new))
    assert entry["status"] == "failed" and heap_files.heap_files("New") == []
    assert entry["error"].startswith("The disk is full: this build had 100.0 MB and needed more")
    assert "session_name='Old')" in entry["error"] and "No space left" in entry["error"]
    with pytest.raises(HeapNoSpace, match="ran out of space with 100.0 MB"):  # the same again
        asyncio.run(_start_and_wait(pool, new))
    _disk(monkeypatch, 500.0)
    asyncio.run(_start_and_wait(pool, new))


async def _start_and_wait(pool, project):
    entry = await pool.start_build("g", str(project))
    await pool.wait(entry, None)
    return entry


def test_a_failed_build_keeps_an_image_it_did_not_touch(pool, tmp_path, monkeypatch):
    import os
    proj = _built(pool, tmp_path, "H")
    os.utime(_image(tmp_path, "H"), (1, 1))
    for f in heap_files.heap_files("H"):
        os.utime(f, (1, 1))
    fake_isabelle(monkeypatch, tmp_path, returncode=1, out=b"*** Bad ROOT\n")
    assert asyncio.run(_start_and_wait(pool, proj))["status"] == "failed"
    assert _image(tmp_path, "H").exists()
    assert pool.delete_unused("g", proj)["deleted"] == "H" and not _image(tmp_path, "H").exists()


def test_a_heap_built_below_another_one_is_recorded(pool, tmp_path, monkeypatch):
    proj = _project(tmp_path, "Top", "session Base = HOL +\n  theories\n    TBase\nsession Top = Base +\n  theories\n    TTop\n")
    (proj / "TBase.thy").write_text("theory TBase imports Main begin\nend\n")
    write_image(tmp_path / "fake_heaps", "Base", [proj / "TBase.thy"])
    fake_isabelle(monkeypatch, tmp_path, out=b"Building Base ...\nFinished Base (0:00:01)\nFinished Top (0:00:01)\n")
    asyncio.run(pool.build("g", str(proj), "Top"))
    assert [e["session_name"] for e in pool.list("g")] == ["Base", "Top"]
    assert pool.view(pool.get("g", str(proj), "Base"))["state"] == "built"


def test_a_record_survives_a_full_disk(pool, tmp_path, monkeypatch):
    proj = _built(pool, tmp_path, "H")
    path = pool._manifest_path("g", proj, "H")
    before = path.read_text()
    real = type(path).write_text

    def full(self, *args, **kw):
        if self.suffix == ".new":
            raise OSError(28, "No space left on device")
        return real(self, *args, **kw)

    monkeypatch.setattr(type(path), "write_text", full)
    pool._persist(pool.list("g")[0])
    assert path.read_text() == before


def test_a_failed_build_deletes_only_what_it_began(pool, tmp_path):
    """A7: images of the last seconds that this build did not begin (its log says so) are kept."""
    from types import SimpleNamespace
    heaps = tmp_path / "fake_heaps"
    root = "session Low = HOL +\n  theories L\nsession Mid = Low +\n  theories M\nsession Top = Mid +\n  theories T\n"
    for name in ("Low", "Mid", "Top"):
        write_image(heaps, name, [])
    entry = {"task_group": "g", "project": str(tmp_path), "session_name": "Top", "root_text": root}
    build = SimpleNamespace(entry=entry, started_at=0.0)
    assert pool._after_build(build, "*** Bad session root", "bad") == "bad"
    assert all(_image(tmp_path, n).exists() for n in ("Low", "Mid", "Top"))
    pool._after_build(build, "Building Mid ...\nMid FAILED\n", "failed")
    assert [_image(tmp_path, n).exists() for n in ("Low", "Mid", "Top")] == [True, False, True]
