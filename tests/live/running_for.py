"""Live check of `running_for_s` through the LSP MCP's own pool and result code.

Not collected by pytest. Needs a server of its own, started with ISABELLE_STEP_TIME_LIMIT_S=10,
ISABELLE_IMPORT_STEP_TIME_LIMIT_S=30:
    python tests/live/running_for.py http://127.0.0.1:PORT DIR CASE
Each case (row, row_imported, loop, forked, loop_imported) has its own prover: run them side by side."""
import asyncio
import json
import os
import sys

URL, DIR, CASE = sys.argv[1], os.path.abspath(sys.argv[2]), sys.argv[3]
os.environ["ISABELLE_MCP_LSP_TASK_GROUP"] = "running_for_" + CASE
os.environ["ISABELLE_MCP_LSP_GYM_URL"] = URL
os.environ["ISABELLE_MCP_LSP_MULTI_FILE"] = "true"
os.environ["ISABELLE_MCP_LSP_LOAD_TIMEOUT"] = "3"

from mcp_servers.lsp import app  # noqa: E402  (after the settings)

LOOP_ML = "let fun loop () = (Time.sleep (seconds 0.1); loop ()) in loop () end"
# steps of a proof script, which run one after the other (the prover runs the tactic twice: 2 s)
STEP = "  apply (tactic \\<open>fn st => (Time.sleep (seconds 1.0); Seq.single st)\\<close>)\n"
ROW = 'lemma "True"\n' + STEP * 25 + "  by simp\n"
LOOP = f"  apply (tactic \\<open>fn _ => {LOOP_ML}\\<close>)\n"
# a terminal proof: the prover forks it, so it runs apart from the evaluation of its command
FORKED = f'lemma "True"\n  by (tactic \\<open>fn _ => {LOOP_ML}\\<close>)\n'
FAILED = []


def check(name, ok, detail):
    print("PASS" if ok else "FAIL", name, detail, flush=True)
    if not ok:
        FAILED.append(name)


def write(name, imports, body):
    path = os.path.join(DIR, name + ".thy")
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"theory {name}\n  imports {imports}\nbegin\n{body}end\n")
    return path


async def times(path, checks):
    """running_for_s of each running command, check by check; `import:` for an imported file."""
    out = []
    for _ in range(checks):
        r = json.loads(await app.isabelle_diagnostic_messages(file_path=path))
        found = {str(c["line"]): c["running_for_s"] for c in r.get("still_running") or []}
        for f in r.get("imported_files") or []:
            found.update({f"import:{c['line']}": c.get("running_for_s", "missing")
                          for c in f.get("running") or []})
        if not found:
            print("nothing running:", json.dumps(r)[:250], flush=True)
        out.append(found)
    return out


def small(seen):
    values = [v for one in seen for v in one.values()]
    return bool(values) and all(isinstance(v, (int, float)) and v <= 2.5 for v in values)


def grows(seen, low, high):
    values = [v for one in seen for v in one.values()]
    return (len(values) >= 2 and all(isinstance(v, (int, float)) for v in values)
            and values == sorted(values) and values[0] < values[-1] and low <= values[-1] <= high)


async def row():
    seen = await times(write("Row", "Main", ROW), 3)
    check("a row of steps of 2 s shows small numbers", small(seen), seen)


async def row_imported():
    write("Base", "Main", ROW)
    seen = await times(write("Top", "Base", ""), 3)
    check("the same in an imported file", small(seen), seen)


async def loop():
    seen = await times(write("Loop", "Main", 'lemma "True"\n' + STEP * 4 + LOOP + "  done\n"), 6)
    seen = [{k: v for k, v in one.items() if k == "9"} for one in seen]
    check("a loop after 4 s of other steps grows to the limit of 10 s, from its own start",
          grows(seen, 6, 16) and min(v for one in seen for v in one.values()) <= 3, seen)


async def forked():
    seen = await times(write("Forked", "Main", FORKED), 5)
    check("a loop in a forked proof grows to the limit", grows(seen, 6, 16), seen)


async def loop_imported():
    write("Base2", "Main", 'lemma "True"\n' + LOOP + "  done\n")
    seen = await times(write("Top2", "Base2", ""), 12)
    check("a loop in an imported file grows to its limit of 30 s", grows(seen, 20, 38), seen)


asyncio.run(globals()[CASE]())
print("RESULT", "FAILED: " + "; ".join(FAILED) if FAILED else "ALL PASS", flush=True)
sys.exit(bool(FAILED))
