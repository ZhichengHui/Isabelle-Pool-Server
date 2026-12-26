"""Whether a built heap still has the text of its sources, decided anew on every call.

The heap itself is the reference: its build database lists the files it was built from, with their
digests. So an edit that was undone leaves the heap usable, files that only lie in the directory
(drafts) do not count, and files outside the directory do. Of ROOT, only the entry of the heap's own
session counts, as in Isabelle's own check (sessions.scala, info_digest)."""
from __future__ import annotations

import hashlib
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from server.app.core.logging import get_logger
from server.app.services.theory_parsing import strip_theory_comments

from .heap_sources import heap_theories

logger = get_logger(__name__)

_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|\\<open>|\\<close>|[‹›]|(?:(?!\\<open>|\\<close>)[^\s"‹›])+')


def _tokens(text: str) -> List[str]:
    """The words of a ROOT file; a string or a cartouche is one token, comments are left out."""
    found: List[str] = []
    depth = 0
    for tok in _TOKEN.findall(strip_theory_comments(text)):
        if depth:
            found[-1] += " " + tok
        else:
            found.append(tok)
        depth += (tok in ("‹", "\\<open>")) - (tok in ("›", "\\<close>") and depth > 0)
    return found


def root_entries(text: str) -> Dict[str, str]:
    """Session name -> its entry in a ROOT file, with the chapter and without the description."""
    chapter, entry = "", None
    found: Dict[str, List[str]] = {}
    tokens = _tokens(text)
    for i, tok in enumerate(tokens):
        after = tokens[i + 1].strip('"') if i + 1 < len(tokens) else ""
        if tok in ("chapter", "chapter_definition"):
            chapter, entry = (after if tok == "chapter" else chapter), None
        elif tok == "session":
            entry = found[after] = ["chapter", chapter]
        if entry is not None and "description" not in (tok, tokens[i - 1] if i else ""):
            entry.append(tok)
    return {name: " ".join(words) for name, words in found.items()}


def _root_changed(entry: Dict[str, Any]) -> bool:
    if entry["root_dir"] != entry["project"]:  # a ROOT the server wrote
        return False
    name = entry["session_name"]
    try:
        now = root_entries((Path(entry["project"]) / "ROOT").read_text(encoding="utf-8"))
    except OSError:
        return True
    return now.get(name) != root_entries(entry.get("root_text", "")).get(name)


_NO_PROOF = re.compile(r"sorry|\\<proof>|(?:.*\W)?(?:quick_and_dirty|skip_proofs)(?:\W.*)?", re.S)


def without_proof(entry: Dict[str, Any]) -> str:
    """Where the text of the heap's own theories or its ROOT entry leaves a proof out, "" when nowhere.
    For the answer of a build: the verdict on a file asks the kernel (Unproved.ML) instead."""
    found = []
    options = root_entries(entry.get("root_text", "")).get(entry["session_name"], "")
    if re.search(r"\b(quick_and_dirty|skip_proofs)\b(?!\s*=\s*\"?false)", options):
        found.append("quick_and_dirty or skip_proofs in its ROOT entry")
    for f in entry.get("theory_files") or []:
        try:
            tokens = _tokens(Path(f["path"]).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        hit = next((t for t in tokens if not t.startswith(('"', "‹", "\\<open>")) and _NO_PROOF.fullmatch(t)), None)
        if hit:
            found.append(f"{f['path']} has {hit}")
    return ", ".join(found[:5]) + (f" and {len(found) - 5} more" if found[5:] else "")


def owns_image(entry: Dict[str, Any], theories: Optional[List[Dict[str, str]]] = None) -> bool:
    """The image of this name on disk was built for `entry`: there is one image file per session
    name, so a build of the same name elsewhere replaces it."""
    theories = heap_theories(entry["session_name"]) if theories is None else theories
    built = {t["path"] for t in theories or []}
    files = entry.get("theory_files") or []
    recorded = {f["path"] for f in files}
    if any("theory" not in f for f in files):  # an older manifest: it may list drafts as well
        return bool(built & recorded)
    return bool(built) and built == recorded


def check(entry: Dict[str, Any]) -> Optional[str]:
    """Why the finished heap `entry` cannot be used now, None when it can. Sets `changed_files`
    and `fingerprint` of the entry."""
    from server.app.services import heap_changes  # it imports heap_pool

    name = entry["session_name"]
    entry["changed_files"] = []
    theories = heap_theories(name)
    if not theories:
        return "its image is not on disk any more"
    if not owns_image(entry, theories):
        return (f"the image {name} on disk was built from other files (such as "
                f"{theories[0]['path']}): there is one image per session name")
    built = heap_changes.built_sources(name)
    changed = sorted(f for f, (_, sha1) in built.items() if heap_changes.file_digest(f) != sha1)
    if _root_changed(entry):
        changed.append(f"{entry['project']}/ROOT (entry of session {name})")
    entry["changed_files"] = changed
    if changed:
        return "changed since it was built: " + ", ".join(changed[:10]) + (
            f" and {len(changed) - 10} more" if len(changed) > 10 else "")
    entry["fingerprint"] = hashlib.sha256(repr(sorted(built.items())).encode()).hexdigest()
    return None


def snapshot(project: Path) -> Dict[str, Optional[str]]:
    """The theories and ROOT files at and below `project`, with their digests."""
    from server.app.services import heap_changes

    paths = [p for pat in ("*.thy", "ROOT", "ROOTS") for p in project.rglob(pat)]
    return {str(p): heap_changes.file_digest(str(p)) for p in sorted(paths)}


def differences(before: Dict[str, Optional[str]], project: Path) -> List[str]:
    """The files that differ from `before`, new and removed ones included."""
    now = snapshot(project)
    return sorted(f for f in {*before, *now} if before.get(f) != now.get(f))


def seconds_since(t: Optional[float]) -> Optional[float]:
    return None if t is None else round(time.time() - t, 1)
