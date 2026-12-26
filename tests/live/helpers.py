"""What the live checks share: they call the MCP's own tool code against a server of their own.

A check is `python tests/live/<check>.py URL EMPTY_DIR [case ...]`, not collected by pytest. The case
`wrapper` turns MULTI_FILE off."""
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
        if isinstance(out, list):  # isabelle_multi_attempt: one entry per candidate
            break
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


def run(cases, default):
    async def main():
        for case in CASES or default:
            await cases[case]()

    asyncio.run(main())
    print("RESULT", "FAILED: " + "; ".join(FAILED) if FAILED else "ALL PASS", flush=True)
    sys.exit(bool(FAILED))
