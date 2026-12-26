"""Live check of the hint for files checked from source again, of isabelle_open on an open file, and
of the deletion of heaps, through the MCP's own tool code.

Not collected by pytest. Needs a server of its own (ISABELLE_SHARED_PROVER_PER_GROUP=true):
    python tests/live/heap_hints.py http://127.0.0.1:PORT EMPTY_DIR [case ...]"""
import asyncio
import json
import os
import logging
import re
import sys
import time

URL, DIR, CASES = sys.argv[1], os.path.realpath(sys.argv[2]), sys.argv[3:]
X = "ISABELLE_MCP_LSP_"
MULTI = "false" if "wrapper" in CASES else "true"
os.environ.update({X + "GYM_URL": URL, X + "MULTI_FILE": MULTI, X + "SHARED_PROVER": "true",
                   X + "FIELD_FROM_IMPORTS": "true", X + "LOAD_TIMEOUT": "15", X + "OPEN_WAIT": "50"})
from mcp_servers.lsp import app  # noqa: E402

logging.disable(logging.INFO)

FAILED = []
RUN = f"{int(time.time()) % 1000000}"  # names of its own for every run on a server
# `by` runs the tactic three times, so this proof takes three times as long
SLEEP = 'lemma "True"\n  by (tactic \\<open>fn st => (Time.sleep (seconds %d.0); ' \
        'resolve_tac \\<^context> @{thms TrueI} 1 st)\\<close>)\n'


def check(name, ok, detail=""):
    print("PASS" if ok else "FAIL", name, str(detail)[:1500], flush=True)
    if not ok:
        FAILED.append(name)


def write(path, text):
    path = os.path.join(DIR, path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def theory(path, imports, body='lemma "True" by simp\n'):
    name = os.path.basename(path)
    return write(path + ".thy", f"theory {name}\n  imports {imports}\nbegin\n{body}end\n")


async def call(tool, *args, **kw):
    for _ in range(12):  # cases side by side: no memory for a start or a build at the moment
        out = json.loads(await tool(*args, **kw))
        if out.get("error") != "memory_pressure" and out.get("status_code") != 503:
            break
        await asyncio.sleep(5)
    return out


async def settled(file):
    """Check until the check is finished; the last answer and every heap_note on the way."""
    notes = []
    for _ in range(30):
        out = await call(app.isabelle_diagnostic_messages, file, severity="error")
        notes += [out["heap_note"]] if "heap_note" in out else []
        if out.get("state") != "still checking" and out.get("error") != "still_opening":
            break
        await asyncio.sleep(1)
    return {"state": None, **out}, notes


async def opened(file, *args):
    out = await call(app.isabelle_open, file, *args)
    last, notes = await settled(file)
    return out, last, ([out["heap_note"]] if "heap_note" in out else []) + notes


async def built(*args):
    for _ in range(20):
        out = await call(app.isabelle_build_heap, *args)
        if out.get("state") not in ("building", "queued"):
            break
    return out


async def follow(case, hint):
    """Do what the hint says: write the ROOT, build, change the imports, open."""
    root = re.search(r"write (\S+/ROOT) with\n(.*?)then call", hint, re.S)
    write(root.group(1), root.group(2))
    build = re.search(r"isabelle_build_heap\((.*?)\)", hint).group(1)
    args = dict(re.findall(r"(\w+)='([^']*)'", build))
    out = await built(args["task_group"], args["project"], args["session_name"])
    check(f"{case}: the heap of the hint builds", out.get("state") == "built", out.get("error") or out.get("message"))
    return args["session_name"]


async def hint(group=f"h{RUN}", where="hint"):
    a = theory(f"{where}/A", "Main", 'lemma a: "True" by simp\n' + SLEEP % 21)
    c = theory(f"{where}/C", "A", 'lemma c: "True" by (rule a)\n' + SLEEP % 10)
    top = theory(f"{where}/Top", "C", 'lemma "True" by (rule c)\n')
    _, last, notes = await opened(top, group)
    check(f"{where}: first check, no hint", last["state"] == "clean" and not notes, (notes, last))
    other = theory(f"{where}/Other", "C")
    _, _, notes = await opened(other, group)
    check(f"{where}: a second file, C not checked again: no hint", not notes, notes)
    for f in (top, other):
        await call(app.isabelle_close, f, destroy=True)
    _, last, notes = await opened(top, group)
    text = "\n".join(notes)
    check(f"{where}: checked again: files, how often, seconds, the call that builds a heap",
          len(notes) == 1 and f"{a} (2nd time), {c} (2nd time)" in text and "soon" not in text
          and 60 <= int(re.search(r"took (\d+) s", text).group(1)) <= 75 and "isabelle_build_heap(" in text, text)
    _, notes = await settled(top)
    check(f"{where}: not repeated", not notes, notes)
    theory(f"{where}/Top", "C", 'lemma "True" by (rule c)\nlemma "True" by simp\n')
    _, notes = await settled(top)
    check(f"{where}: the file itself changed: no hint", not notes, notes)
    if not text or "wrapper" in CASES:
        await call(app.isabelle_close, top, destroy=True)
        return
    heap = await follow(where, text)
    await call(app.isabelle_close, top, destroy=True)
    _, _, notes = await opened(top, group)
    text = "\n".join(notes)
    check(f"{where}: the heap exists: the call that opens the file on it",
          "(3rd time)" in text and "contains them with the same content" in text
          and f"heap_session='{heap}')" in text and f'"{heap}.C" for C' in text, text)
    theory(f"{where}/Top", f'"{heap}.C"', 'lemma "True" by (rule c)\n')
    t = time.time()
    out, last, notes = await opened(top, group, heap)
    check(f"{where}: after it nothing is checked again", last["state"] == "clean" and time.time() - t < 30
          and "moved" in out and not notes, f"{time.time() - t:.0f} s {out.get('moved')} {notes}")
    # C changes: it is checked because of the change; A is as before, and the heap is out of date
    theory(f"{where}/C", "A", 'lemma c: "True" by (rule a)\nlemma c2: "True" by simp\n' + SLEEP % 10)
    theory(f"{where}/Top", "C", 'lemma "True" by (rule c)\n')
    await call(app.isabelle_close, top, destroy=True)
    _, _, notes = await opened(top, group)
    text = "\n".join(notes)
    check(f"{where}: a changed file is not named, the unchanged one is, with a new heap for it",
          text.partition(" This took")[0].endswith(f"changed: {a} (4th time).") and 'theories "A"' in text
          and heap not in text and re.search(rf'in {c} import "\w+\.A" for A', text), text)
    await call(app.isabelle_close, top, destroy=True)


async def wrapper():
    """MULTI_FILE off: the imports are loaded when the session starts."""
    await hint(f"w{RUN}", "wrapper")


async def move():
    group, hx, hy, hz = f"m{RUN}", f"HX{RUN}", f"HY{RUN}", f"HZ{RUN}"
    for name in (hx, hy):
        write(f"{name}/ROOT", f"session {name} = HOL +\n  theories T{name}\n")
        theory(f"{name}/T{name}", "Main", f'lemma {name}: "True" by simp\n')
    built_ = await asyncio.gather(*(built(group, f"{DIR}/{n}", n) for n in (hx, hy)))
    check("move: heaps", all(b.get("state") == "built" and b.get("size_mb", 1.1) > 1 for b in built_),
          [(b.get("state"), b.get("size_mb"), b.get("error")) for b in built_])
    f, g = theory("move/F", f'"{hx}.T{hx}"'), theory("move/G", f'"{hx}.T{hx}"')
    for x in (f, g):
        await opened(x, group, hx)
    theory("move/F", f'"{hy}.T{hy}"', f'lemma "True" by (rule {hy})\n')
    out, last, _ = await opened(f, group, hy)
    check("move: isabelle_open with another heap moves the file and says so",
          out["heap_session"] == hy and "moved" in out and last["state"] == "clean", out)
    out = await call(app.isabelle_open, f)
    check("move: without a heap it stays", out["heap_session"] == hy and "moved" not in out, out)
    _, last, _ = await opened(g)
    check("move: the other file of the old heap goes on", last["state"] == "clean", last)
    try:
        failed = await app.isabelle_open(f, group, "Nowhere")
    except Exception as e:  # noqa: BLE001
        failed = repr(e)
    last, notes = await settled(f)
    check("move: a heap that does not exist: the file stays where it was",
          last["state"] == "clean" and any("still open with" in n for n in notes), (failed, notes))
    # deletion
    out = await call(app.isabelle_delete_heap, group, f"{DIR}/{hx}")
    check("delete: refused, the open file named", g in out.get("error", "") and out["status_code"] == 409, out)
    write(f"{hz}/ROOT", f"session {hz} = {hx} +\n  theories TZ\n")
    write(f"{hz}/ROOTS", f"{DIR}/{hx}\n")
    theory(f"{hz}/TZ", f'"{hx}.T{hx}"')
    check(f"delete: a heap on {hx}", (await built(group, f"{DIR}/{hz}"))["state"] == "built")
    await call(app.isabelle_close, g, destroy=True)
    out = await call(app.isabelle_delete_heap, group, f"{DIR}/{hx}")
    check("delete: refused, the heap on it named", f"the heap {hz}" in out.get("error", ""), out)
    out = await call(app.isabelle_delete_heap, f"other{RUN}", f"{DIR}/{hx}")
    check("delete: another group cannot", out.get("status_code") == 404, out)
    for name in (hz, hx):
        out = await call(app.isabelle_delete_heap, group, f"{DIR}/{name}")
        check(f"delete: {name}", out.get("deleted") == name and out["freed_mb"] > 1, out)
    status = await call(app.isabelle_heap_status, group)
    check("status: sizes and disk", [h["session_name"] for h in status["heaps"]] == [hy]
          and status["disk"]["free_mb"] > 0 and not any(
              h["session"] in (hx, hz) for h in status["available_heaps"]), status["disk"])
    await call(app.isabelle_close, f, destroy=True)


async def full():
    """Needs a small volume for the heaps (about 150 MB)."""
    def heap(name, mb):
        write(f"{name}/ROOT", f"session {name} = HOL +\n  theories T{name}\n")
        theory(f"{name}/T{name}", "Main", "".join(
            f'ML \\<open>val x{i} = Array.tabulate (10 * 262144, fn i => i * 7919 mod 1000003 + i)\\<close>\n'
            for i in range(mb // 10)))
        return built("g5", f"{DIR}/{name}", name)
    status = await call(app.isabelle_heap_status, "g5")
    print("disk", status.get("disk"), flush=True)
    out = await heap("F1", 40)
    check("full: a heap that fits", out["state"] == "built", (out.get("size_mb"), out.get("error")))
    out = await heap("F2", 200)
    check("full: a heap that does not fit fails and names the heap that could go",
          out.get("state") == "failed" and "disk is full" in out["error"]
          and "isabelle_delete_heap(task_group='g5'" in out["error"] and "F1" in out["error"], out.get("error"))
    status = await call(app.isabelle_heap_status, "g5")
    check("full: nothing is left of it", [(h["session_name"], h["size_mb"] > 0) for h in status["heaps"]]
          == [("F1", True), ("F2", False)] and not any(
              h["session"] == "F2" for h in status["available_heaps"]), status["disk"])
    t = time.time()
    out = await heap("F2", 200)
    check("full: the same build is refused before it starts", out.get("status_code") == 507 and time.time() - t < 10, out)
    check("full: F1 still works", (await opened(theory("full/U", '"F1.TF1"'), "g5", "F1"))[1]["state"] == "clean")
    await call(app.isabelle_close, f"{DIR}/full/U.thy", destroy=True)


async def main():
    for case in CASES or ["hint", "move"]:
        await globals()[case]()

asyncio.run(main())
print("RESULT", "FAILED: " + "; ".join(FAILED) if FAILED else "ALL PASS", flush=True)
sys.exit(bool(FAILED))
