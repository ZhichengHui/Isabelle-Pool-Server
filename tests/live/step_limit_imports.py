"""Live check of the step time limit in imported files and of the bounded wait for the prover.

Not collected by pytest. Needs a server of its own, started with ISABELLE_STEP_TIME_LIMIT_S=10,
ISABELLE_IMPORT_STEP_TIME_LIMIT_S=30:
    python tests/live/step_limit_imports.py http://127.0.0.1:PORT EMPTY_DIR [case ...]"""
import json
import os
import sys
import time

import httpx

URL, DIR, CASES = sys.argv[1], os.path.abspath(sys.argv[2]), sys.argv[3:]
FAILED = []
LOOP = 'ML_val \\<open>let fun loop () = (Time.sleep (seconds 0.1); loop ()) in loop () end\\<close>\n'
# a proof method that reports an error (of a forked part), then goes on running
METHOD = """method_setup early = \\<open>Scan.succeed (fn _ =>
  let
    val _ = Execution.fork {name = "early", pos = Position.thread_data (), pri = 0}
      (fn () => error "early error");
    fun loop () = (Time.sleep (seconds 0.1); loop ());
  in loop () end)\\<close>
"""


def check(name, ok, detail=""):
    print("PASS" if ok else "FAIL", name, detail, flush=True)
    if not ok:
        FAILED.append(name)


class File:
    """A session showing one file, synced from disk."""

    def __init__(self, case, folder=None):
        self.dir = os.path.join(DIR, folder or case)
        os.makedirs(self.dir)
        self.http = httpx.Client(base_url=URL, timeout=300)
        r = self.http.post("/api/v1/sessions/acquire", json={
            "theories": ["Main"], "field": "HOL", "task_group": case, "reuse_dirty": False})
        r.raise_for_status()
        self.sid, self.headers = r.json()["session_id"], {"X-Lease-Id": r.json()["lease_id"]}

    def write(self, name, imports, body):
        with open(os.path.join(self.dir, name + ".thy"), "w", encoding="utf-8") as f:
            f.write(f"theory {name}\n  imports {imports}\nbegin\n{body}end\n")

    def load(self, name, timeout):
        text = open(os.path.join(self.dir, name + ".thy"), encoding="utf-8").read()
        t = time.time()
        r = self.http.put(f"/api/v1/sessions/{self.sid}/document", headers=self.headers, json={
            "text": text, "thy_name": name, "report": True, "timeout": timeout,
            "master_dir": self.dir, "file_path": os.path.join(self.dir, name + ".thy"), "from_disk": True, "keep_on_timeout": True})
        return r.status_code, r.json(), time.time() - t

    def close(self):
        self.http.delete(f"/api/v1/sessions/{self.sid}", headers=self.headers)


def until_stopped(f, name, limit):
    t = time.time()
    body = {}
    while time.time() - t < limit:
        _, body, _ = f.load(name, 3)
        if body.get("error_kind") == "step_timeout":
            break
        time.sleep(1)
    return body, time.time() - t


def imported():
    f = File("imported")
    f.write("Base", "Main", LOOP)
    f.write("Top", "Base", 'lemma "True" by simp\n')
    body, took = until_stopped(f, "Top", 75)
    shown = json.dumps((body.get("report") or {}).get("imports"))
    check("a loop in an imported file is stopped at the larger limit",
          body.get("error_kind") == "step_timeout" and took >= 25, f"{took:.0f} s {shown}")
    check("the message names file and line", "line 4 of " in shown and "Base.thy ran longer" in shown)
    f.close()


def error_first():
    f = File("error_first")
    f.write("Method", "Main", METHOD)
    f.write("Own", "Method", 'lemma "True"\n  apply early\n  done\n')
    body, took = until_stopped(f, "Own", 45)
    check("a command that reported an error and still runs is stopped",
          body.get("error_kind") == "step_timeout",
          f"{took:.0f} s {json.dumps((body.get('report') or {}).get('commands'))[:500]}")
    f.close()


def clock():
    """The time of a running step goes on while a later sync loads many theories."""
    f = File("clock")
    f.write("Base", "Main", LOOP)
    f.write("Top", "Base", 'lemma "True" by simp\n')
    start = time.time()
    f.load("Top", 1)
    time.sleep(20)
    f.write("Top", 'Base "HOL-Probability.Probability"', 'lemma "True" by simp\n')
    waiting = "theories from source" in str(f.load("Top", 1)[1].get("error"))
    body, _ = until_stopped(f, "Top", 300)  # the answer comes when the library is loaded: 90 to 120 s
    check("a step is stopped although the file is being synced",
          waiting and body.get("error_kind") == "step_timeout",
          f"{time.time() - start:.0f} s, see the time of the stop in the server's log")
    f.close()


def edits():
    """What the limits must not change: all errors together, dropped and changed imports, queries."""
    f, g = File("edits"), File("edits", "edits2")
    f.write("A", "Main", 'lemma a: "True" by simp\n')
    f.write("B", "Main", 'lemma b: "False" by simp\nlemma b2: "False" by simp\n')
    f.write("Top", "A B", 'lemma "True" by (rule a)\nlemma "False" by simp\nlemma "False" by simp\n')
    report = f.load("Top", 30)[1]["report"]
    failed = [c["line"] for c in report["commands"] if c["status"] == "failed"]
    check("all errors of the file and its imports come together",
          failed == [5, 6] and [i["errors_total"] for i in report["imports"]] == [2], str(failed))
    f.write("Top", "A", 'lemma t: "True" by (rule a)\n')
    check("an import dropped", f.load("Top", 30)[1]["success"])
    f.write("B", "Main", 'lemma b: "True" by simp\n')
    f.write("Top", "A B", 'lemma t: "True" by (rule b)\n')
    check("an import changed and taken back", f.load("Top", 30)[1]["success"])
    for _ in range(2):
        r = f.http.post(f"/api/v1/sessions/{f.sid}/diagnostic", headers=f.headers,
                        json={"command": "thm t"})
        check("a query after the end", r.status_code == 200 and "True" in r.text, r.text[:150])
    g.write("Other", "Main", 'lemma o: "True" by simp\n')
    check("another file of the group", g.load("Other", 30)[1]["success"])
    f.close()
    check("it stays after the first is closed", g.load("Other", 30)[1]["success"])
    g.close()


def loading():
    f = File("loading")
    f.write("Big", '"HOL-Probability.Probability"', 'lemma "True" by simp\n')
    for k in range(2):
        status, body, took = f.load("Big", 1)
        check(f"call {k + 1} on a big import ends with its limit", status == 200 and took < 12,
              f"{took:.1f} s {status} {json.dumps(body)[:300]}")
        if k == 0:
            check("it says what is loading", "theories from source: " in str(body.get("error")))
    f.close()


for case in CASES or ["imported", "error_first", "clock", "edits", "loading"]:
    globals()[case]()
print("RESULT", "FAILED: " + "; ".join(FAILED) if FAILED else "ALL PASS", flush=True)
sys.exit(bool(FAILED))
