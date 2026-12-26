"""`isabelle build` without Isabelle: writes the log, the image and the build database that a build
of the ROOT in `-d` would leave, so that the heap pool reads what it reads in production."""
from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from pathlib import Path

from server.app.services import image_select

PLATFORM = "polyml-5.9.2_x86_64_32-linux"


def write_image(heaps: Path, name: str, files, inputs=("Pure", "HOL")) -> Path:
    """The image `name` with its database, built from the present text of `files`."""
    directory = heaps / PLATFORM
    (directory / "log").mkdir(parents=True, exist_ok=True)
    image, db = directory / name, directory / "log" / f"{name}.db"
    image.write_bytes(b"heap")
    db.unlink(missing_ok=True)
    con = sqlite3.connect(db)
    con.execute("create table isabelle_exports (session_name, theory_name)")
    con.execute("create table isabelle_session_info (sources, input_heaps)")
    con.executemany("insert into isabelle_exports values (?, ?)",
                    [(name, f"{name}.{f.stem}") for f in files if f.suffix == ".thy"])
    sources = ["sha <meta_info>"] + [f"{hashlib.sha1(f.read_bytes()).hexdigest()} {f}" for f in files]
    con.execute("insert into isabelle_session_info values (?, ?)",
                ("\n".join(sources), "\n".join(f"sha {i}" for i in inputs)))
    con.commit()
    con.close()
    return image


def session_theories(root_dir: Path, name: str):
    """The theory files a session of ROOT names (`theories` is the last keyword of the entry)."""
    entry = (root_dir / "ROOT").read_text().split(f"session {name} ", 1)[1].split("\nsession ", 1)[0]
    base = Path(entry.split('directories "', 1)[1].split('"', 1)[0]) if 'directories "' in entry else root_dir
    return [(base / f"{t}.thy").resolve() for t in entry.split("theories", 1)[1].replace('"', "").split()]


class FakeProc:
    def __init__(self, returncode=0, delay=0.0, finish=None):
        self.returncode, self.pid = None, 2 ** 30  # no such process group
        self._rc, self._delay, self._finish = returncode, delay, finish

    async def wait(self):
        delay, self._delay = self._delay, 0  # a second wait comes after the process was stopped
        await asyncio.sleep(delay)
        if self.returncode is None and self._finish is not None:
            self._finish()
        self.returncode = self._rc
        return self._rc


def fake_isabelle(monkeypatch, tmp_path, returncode=0, delay=0.0, out=b"Build OK\n"):
    """Returns the list of the commands run; the images are written to tmp_path/fake_heaps."""
    heaps = tmp_path / "fake_heaps"
    monkeypatch.setattr(image_select, "_env", {
        "ISABELLE_HEAPS": str(heaps), "ISABELLE_HEAPS_SYSTEM": "", "ML_SYSTEM": "polyml-5.9.2",
        "ISABELLE_HOME": "/none", "USER_HOME": str(tmp_path)})
    commands = []

    async def fake(*args, **kwargs):
        commands.append(args)
        kwargs["stdout"].write(out)
        kwargs["stdout"].flush()
        root_dir, name = Path(args[args.index("-d") + 1]), args[-1]
        files = session_theories(root_dir, name) if returncode == 0 else []
        return FakeProc(returncode, delay, lambda: files and write_image(heaps, name, files))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake)
    return commands
