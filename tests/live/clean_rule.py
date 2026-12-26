"""Live check of the rule for `clean` (server/app/services/verdict.py): the state is `clean` only when
the file as it is on disk now, with everything it imports and its heap, is proved to its final `end`.

Not collected by pytest. Needs a server of its own (ISABELLE_SHARED_PROVER_PER_GROUP=true):
    python tests/live/clean_rule.py http://127.0.0.1:PORT EMPTY_DIR [case ...]
`died` ends the provers whose HOME is this process's HOME."""
import asyncio
import json
import os
import signal
import time

from helpers import CASES, DIR, RUN, SLEEP, app, built, call, check, opened, run, settled, theory, write

WRAPPER = "wrapper" in CASES


async def expect(name, file, state, *words, tool=None):
    last, _ = await settled(file)
    text = json.dumps(last)
    check(name, last["state"] == state and all(w in text for w in words)
          and last.get("success", last["state"] == "clean") == (state == "clean"), last)
    return last


async def try_open(*args):
    """isabelle_open; the error text when it is refused."""
    try:
        return json.dumps(await call(app.isabelle_open, *args))
    except Exception as e:  # noqa: BLE001
        return str(e)


async def text():
    """A1, C20: what the text of the file and of its imports leaves open."""
    g, d = f"t{RUN}", "text" + ("w" if WRAPPER else "")
    t = write(f"{d}/T.thy", 'theory T\n  imports Main\nbegin\nlemma "True"\n')
    await opened(t, g)
    await expect("text: ends inside a proof", t, "incomplete", "not finished")
    write(f"{d}/T.thy", 'theory T\n  imports Main\nbegin\nlemma a: "True" by simp\n')
    await expect("text: no final end", t, "incomplete", "final `end`")
    theory(f"{d}/T", "Main", 'lemma a: "True" by simp\n')
    await expect("text: complete", t, "clean")
    for step in ("sorry", "\\<proof>", "oops"):
        theory(f"{d}/T", "Main", f'lemma a: "False" {step}\n')
        await expect(f"text: {step}", t, "incomplete", "line 4")
    theory(f"{d}/T", "Main", 'lemma a: "False" by (tactic \\<open>Skip_Proof.cheat_tac \\<^context> 1\\<close>)\n')
    await expect("text: cheating without the word sorry", t, "incomplete", "T.a")
    write(f"{d}/T.thy", 'theory T\n  imports Main\n  options [skip_proofs]\nbegin\nlemma "False" by simp\nend\n')
    last, _ = await settled(t)
    check("text: skip_proofs in the header", last["state"] in ("incomplete", "errors"), last)
    b = theory(f"{d}/B", "Main", 'lemma b: "False" sorry\n')
    theory(f"{d}/T", "B", 'lemma "False" by (rule b)\n')
    await expect("text: sorry in an import", t, "incomplete", "B")
    theory(f"{d}/B", "Main", 'lemma b: "True" by simp\n')
    theory(f"{d}/T", "B", 'lemma "True" by (rule b)\n')
    await expect("text: the import is repaired", t, "clean")
    theory(f"{d}/B", "Main", 'lemma b: "True" by simp\nlemma "False" by simp\n')
    last, _ = await settled(t)
    check("text: a failed proof in an import", last["state"] == "errors", last)
    os.replace(b, b + ".gone")
    last, _ = await settled(t)
    check("text: the import is gone", last["state"] == "errors" or "B.thy" in last.get("detail", ""), last)
    await call(app.isabelle_close, t, destroy=True)


async def wrapper():
    """The cases that work without MULTI_FILE."""
    await text()
    await names()
    await heap()
    await loaded()
    await header()


async def names():
    """A8: the header names another theory than the file; A5: cyclic imports."""
    g, d = f"n{RUN}", "names" + ("w" if WRAPPER else "")
    theory(f"{d}/A", "Main", 'lemma "True" by simp\n')
    b = write(f"{d}/B.thy", 'theory A\n  imports Main\nbegin\nlemma "False" by simp\nend\n')
    await opened(b, g)
    await expect("names: another theory in the header", b, "errors", "B.thy", "theory A")
    theory(f"{d}/B", "Main", 'lemma "True" by simp\n')
    await expect("names: repaired", b, "clean")
    write(f"{d}/B.thy", 'theory C\n  imports Main\nbegin\nend\n')
    await expect("names: another name later, without such a file", b, "errors", "B.thy", "theory C")
    await call(app.isabelle_close, b, destroy=True)
    if not WRAPPER:
        for name, imports in (("Cyc", "Cyc"), ("P", "Q")):
            theory(f"{d}/Q", "P")
            c, t = theory(f"{d}/{name}", imports), time.time()
            _, last, _ = await opened(c, g)
            check(f"names: {name} imports itself", last["state"] == "errors" and "yclic" in json.dumps(last)
                  and time.time() - t < 60, last)
            await call(app.isabelle_close, c, destroy=True)


def project(name, parent="HOL", options="", body='lemma v: "True" by simp\n', imports="Main", more=""):
    write(f"{name}/ROOT", f"session {name} = {parent} +{options}\n  theories A{name}\n{more}")
    return theory(f"{name}/A{name}", imports, body)


async def heap():
    """A2, A4: the heap's files change; every route to a session on it."""
    g, h = f"h{'w' if WRAPPER else ''}{RUN}", f"H{'w' if WRAPPER else ''}{RUN}"
    d = "heap" + ("w" if WRAPPER else "")
    source = project(h, body='definition k :: nat where "k = 1"\n')
    check("heap: built", (await built(g, f"{DIR}/{h}", h))["state"] == "built")
    x = theory(f"{d}/X", f'"{h}.A{h}"', 'lemma "k = 1" by (simp add: k_def)\n')
    out, last, _ = await opened(x, g, h)
    check("heap: a file on it is clean", last["state"] == "clean" and out.get("state") in ("clean", "still checking"), last)
    good = open(source, encoding="utf-8").read()
    open(source, "w", encoding="utf-8").write(good.replace('"k = 1"', '"k = 2"'))
    await expect("heap: its file changed", x, "outdated", source, "isabelle_build_heap")
    y = theory(f"{d}/Y", f'"{h}.A{h}"', 'lemma "k = 1" by (simp add: k_def)\n')
    for way, args in (("heap_session", (y, g, h)), ("its imports", (y, g))):
        text = await try_open(*args)
        last = json.loads(await app.isabelle_diagnostic_messages(y)) if "opened" in text else {}
        check(f"heap: a second file by {way} while the prover lives", last.get("state") != "clean", (text, last))
        if "opened" in text:
            await call(app.isabelle_close, y, destroy=True)
    for args in ({"imports": [f"{h}.A{h}"], "task_group": g}, {"heap_session": h, "imports": [f"{h}.A{h}"], "task_group": g}):
        out = await call(app.isabelle_run_code, 'lemma "k = 1" by (simp add: k_def)', **args)
        check(f"heap: run_code, {len(args)} arguments", not out.get("success") and out.get("state") != "clean", out)
    await call(app.isabelle_close, x)  # released warm, or ended because it is out of date
    text = await try_open(x, g, h)
    check("heap: opened again after the release", '"clean"' not in text and "stale" in text, text)
    open(source, "w", encoding="utf-8").write(good)
    await opened(x, g, h)
    await expect("heap: the change is undone", x, "clean")
    open(source, "w", encoding="utf-8").write(good.replace('"k = 1"', '"k = 2"'))
    check("heap: built again", (await built(g, f"{DIR}/{h}", h))["state"] == "built")
    await expect("heap: the open file uses the new version", x, "errors")
    _, last, _ = await opened(y, g)
    check("heap: a new file uses the new version", last["state"] == "errors", last)
    for f in (x, y):
        await call(app.isabelle_close, f, destroy=True)


async def unproved():
    """A3: a heap, or one below it, with theorems that were never proved."""
    g = f"u{RUN}"
    for i, (options, body) in enumerate((
            ("\n  options [quick_and_dirty]", 'lemma v: "False" sorry\n'),
            ("\n  options [skip_proofs]", 'lemma v: "False" by simp\n'))):
        n, m = f"U{i}{RUN}", f"V{i}{RUN}"
        project(n, options=options, body=body)
        out = await built(g, f"{DIR}/{n}", n)
        check(f"unproved: the build says it {i}", out["state"] == "built" and "no proof" in out["message"], out)
        project(m, parent=n, imports=f'"{n}.A{n}"', body='lemma w: "False" by (rule v)\n')
        write(f"{m}/ROOTS", f"{DIR}/{n}\n")
        check(f"unproved: a heap on it {i}", (await built(g, f"{DIR}/{m}", m))["state"] == "built")
        for low, fact in ((n, "v"), (m, "w")):
            x = theory(f"unproved/X{low}", f'"{low}.A{low}"', f'lemma "False" by (rule {fact})\n')
            await opened(x, g, low)
            await expect(f"unproved: a file on {low[0]}{i}", x, "incomplete", f"A{n}.v")
            await call(app.isabelle_close, x, destroy=True)
        out = await call(app.isabelle_run_code, 'lemma "True" by simp', imports=[f"{n}.A{n}"], task_group=g, heap_session=n)
        check(f"unproved: run_code {i}", out["state"] == "incomplete" and not out["success"], out)


async def code():
    """isabelle_run_code and the other tools give the same state."""
    g = f"c{RUN}"
    for name, chunk, state in (
            ("body", 'lemma "True" by simp', "clean"), ("body with sorry", 'lemma "False" sorry', "incomplete"),
            ("body with an open proof", 'lemma "True"', "incomplete"), ("wrong body", 'lemma "False" by simp', "errors"),
            ("theory", 'theory Q imports Main begin lemma "True" by simp end', "clean"),
            ("theory without end", 'theory Q imports Main begin lemma "True" by simp', "incomplete")):
        out = await call(app.isabelle_run_code, chunk, task_group=g)
        check(f"code: {name}", out.get("state") == state and out["success"] == (state == "clean"), out)
    t = theory("code/T", "Main", 'lemma a: "False" sorry\n')
    await opened(t, g)
    for tool in (app.isabelle_open, app.isabelle_sync, app.isabelle_last_report, app.isabelle_diagnostic_messages):
        out = await call(tool, t)
        check(f"code: {tool.__name__}", out.get("state") == "incomplete" and out.get("success") is False
              and not (out.get("report") or {}).get("success"), {k: out.get(k) for k in ("state", "success")})
    out = await call(app.isabelle_multi_attempt, t, 4, ['lemma b: "False" \\<proof>'])
    check("code: \\<proof> as a candidate", isinstance(out, list) and out[0]["used_sorry"] is True
          and not out[0]["timed_out"], out)
    await call(app.isabelle_close, t, destroy=True)


async def during():
    """A file, an import or a loaded file changes while the check runs."""
    g = f"d{RUN}"
    imported = theory("during/B", "Main", 'lemma b: "True" by simp\n')
    top = theory("during/T", "B", SLEEP % 3 + 'lemma c: "True" by simp\n')
    await opened(top, g)
    for what, change in (
            ("import", lambda: theory("during/B", "Main", 'lemma b: "False" by simp\n')),
            ("file", lambda: theory("during/T", "B", 'lemma "False" by simp\n'))):
        theory("during/B", "Main", 'lemma b: "True" by simp\n')
        theory("during/T", "B", f'lemma n{what}: "True" by simp\n' + SLEEP % 3)
        check_ = asyncio.create_task(call(app.isabelle_diagnostic_messages, top))
        await asyncio.sleep(4)
        change()
        out = await check_
        check(f"during: the {what} changes while it is checked", out["state"] != "clean", out)
        last, _ = await settled(top)
        check(f"during: the {what}, checked again", last["state"] == "errors", last)
    del imported
    await call(app.isabelle_close, top, destroy=True)


async def loaded():
    """A file that a command loads (ML_file) changes."""
    g, d = f"l{'w' if WRAPPER else ''}{RUN}", "loaded" + ("w" if WRAPPER else "")
    ml = write(f"{d}/x.ML", "val x = 1;\n")
    t = theory(f"{d}/L", "Main", 'ML_file "x.ML"\nlemma "True" by simp\n')
    await opened(t, g)
    await expect("loaded: clean", t, "clean")
    write(f"{d}/x.ML", "val x = 1 + true;\n")
    last, _ = await settled(t)
    check("loaded: the ML file is wrong now", last["state"] in ("errors", "outdated"), last)
    await call(app.isabelle_close, t, destroy=True)
    os.replace(ml, ml + ".gone")


async def header():
    """An import that the file needs is taken out of its header, or put in."""
    g, d = f"e{'w' if WRAPPER else ''}{RUN}", "header" + ("w" if WRAPPER else "")
    theory(f"{d}/B", "Main", 'lemma b: "True" by simp\n')
    t = theory(f"{d}/T", "B", 'lemma "True" by (rule b)\n')
    await opened(t, g)
    await expect("header: with its import", t, "clean")
    theory(f"{d}/T", "Main", 'lemma "True" by (rule b)\n')
    await expect("header: without it", t, "errors")
    theory(f"{d}/T", "Main", 'lemma "True" by simp\n')
    await expect("header: not needed", t, "clean")
    theory(f"{d}/C", "Main", 'lemma c: "False" by simp\n')
    theory(f"{d}/T", "C", 'lemma "True" by simp\n')
    last, _ = await settled(t)
    check("header: a wrong import put in", last["state"] == "errors", last)
    theory(f"{d}/C", "Main", 'lemma c: "True" by simp\n')
    await expect("header: that import repaired", t, "clean")
    theory(f"{d}/C", "Main", 'lemma c: "False" by simp\n')
    u = theory(f"{d}/U", "C", 'lemma "True" by simp\n')
    _, last, _ = await opened(u, g)
    check("header: opened with a wrong import", last["state"] == "errors", last)
    await call(app.isabelle_close, u, destroy=True)
    await call(app.isabelle_close, t, destroy=True)


async def links():
    """The file, its directory and the heap's directory behind symlinks."""
    g, h = f"s{RUN}", f"S{RUN}"
    real = theory("links/real/T", "B", 'lemma "True" by (rule b)\n')
    theory("links/real/B", "Main", 'lemma b: "True" by simp\n')
    os.symlink(f"{DIR}/links/real", f"{DIR}/links/way")
    os.symlink(real, f"{DIR}/links/Other.thy")
    _, last, _ = await opened(f"{DIR}/links/way/T.thy", g)
    check("links: a directory", last["state"] == "clean", last)
    _, last, _ = await opened(f"{DIR}/links/Other.thy", g)
    check("links: a file under another name is the file it points to", last["state"] == "clean", last)
    theory("links/way/B", "Main", 'lemma b: "False" by simp\n')
    await expect("links: the import changed over the link", f"{DIR}/links/way/T.thy", "errors")
    await call(app.isabelle_close, real, destroy=True)
    source = project(h)
    os.symlink(f"{DIR}/{h}", f"{DIR}/links/{h}")
    check("links: heap", (await built(g, f"{DIR}/links/{h}", h))["state"] == "built")
    x = theory("links/X", f'"{h}.A{h}"')
    await opened(x, g, h)
    await expect("links: a file on it", x, "clean")
    with open(source, "a", encoding="utf-8") as f:
        f.write("(* changed *)\n")
    await expect("links: its file changed", x, "outdated")
    await call(app.isabelle_close, x, destroy=True)


async def idle():
    """Released because idle, then opened by the next call."""
    g, h = f"i{RUN}", f"I{RUN}"
    source = project(h)
    check("idle: heap", (await built(g, f"{DIR}/{h}", h))["state"] == "built")
    x = theory("idle/X", f'"{h}.A{h}"')
    y = theory("idle/Y", "Main")
    await opened(x, g, h)
    await opened(y, g)
    print("released", await app.pool.release_idle_bindings(0.0), flush=True)
    with open(source, "a", encoding="utf-8") as f:
        f.write("(* changed *)\n")
    theory("idle/Y", "Main", 'lemma "False" by simp\n')
    try:
        text = await app.isabelle_diagnostic_messages(x)
    except Exception as e:  # noqa: BLE001
        text = str(e)
    check("idle: the heap changed meanwhile", '"clean"' not in text and "isabelle_build_heap" in text, text)
    await expect("idle: the file changed meanwhile", y, "errors")
    check("idle: heap again", (await built(g, f"{DIR}/{h}", h))["state"] == "built")
    await expect("idle: after the build", x, "clean")
    for f in (x, y):
        await call(app.isabelle_close, f, destroy=True)


async def sessions():
    """Imports by the name of a session of the project (from source), and its ROOT; C7."""
    g, s, o = f"p{RUN}", f"P{RUN}", f"Solution{RUN}"
    write("sess/.git", "")
    write(f"sess/{s}/ROOT", f"session {s} = HOL +\n  theories A\n")
    theory(f"sess/{s}/A", "Main", 'lemma a: "False" sorry\n')
    x = theory("sess/X", f'"{s}.A"', 'lemma "True" by simp\n')
    await opened(x, g)
    await expect("sessions: sorry in a theory of the project", x, "incomplete", "A.thy")
    theory(f"sess/{s}/A", "Main", 'lemma a: "True" by simp\n')
    await expect("sessions: repaired", x, "clean")
    theory(f"sess/{s}/two/A", "Main", 'lemma a: "True" by simp\nlemma "False" by simp\n')
    write(f"sess/{s}/ROOT", f"session {s} in two = HOL +\n  theories A\n")
    last, _ = await settled(x)
    check("sessions: ROOT names another directory now", last["state"] != "clean", last)
    await call(app.isabelle_close, x, destroy=True)
    # C7: a ROOT owns the directory whose files a heap of the hint's form takes
    theory("sess/M", "Main", 'lemma m: "True" by simp\n')
    write("sess/ROOT", f"session {o} = HOL +\n  theories Top\n")
    write(f"sess/un/ROOT", f'session Un{RUN} = HOL +\n  directories "{DIR}/sess"\n  theories M\n')
    out = await built(g, f"{DIR}/sess/un", f"Un{RUN}")
    check("sessions: the heap builds beside another ROOT", out["state"] == "built", out.get("error"))
    top = theory("sess/Top", f'"Un{RUN}.M"', 'lemma "True" by (rule m)\n')
    for args in ((top, g, f"Un{RUN}"), (top, g)):
        try:
            _, last, _ = await opened(*args)
        except Exception as e:  # noqa: BLE001
            last = {"state": None, "error": str(e)}
        check(f"sessions: opened with {len(args) - 2} heap_session", last["state"] == "clean", last)
        await call(app.isabelle_close, top, destroy=True)


async def failed():
    """A7: a build that fails keeps the heap below it, which it finished."""
    g, low, top = f"f{RUN}", f"Low{RUN}", f"Top{RUN}"
    write(f"{low}/ROOT", f"session {low} = HOL +\n  theories Low\nsession {top} in top = {low} +\n  theories Top\n")
    theory(f"{low}/Low", "Main")
    theory(f"{low}/top/Top", f'"{low}.Low"', 'lemma "False" by simp\n')
    out = await built(g, f"{DIR}/{low}", top)
    check("failed: the build fails", out["state"] == "failed", out)
    status = await call(app.isabelle_heap_status, g)
    check("failed: the heap below is kept", [(h["session_name"], h["size_mb"] > 0) for h in status["heaps"]
                                            if h["session_name"] == low] == [(low, True)], status["heaps"])
    x = theory("failed/X", f'"{low}.Low"')
    text = await try_open(x, g, low)
    check("failed: and can be used", "opened" in text and (await settled(x))[0]["state"] == "clean", text)
    # a build that never begins (a mistake in ROOT) deletes nothing
    write(f"{low}/ROOT", f"session {low} = HOL +\n  theories Low Missing\n")
    theory("failed/X", f'"{low}.Low"', "")
    out = await built(g, f"{DIR}/{low}", low)
    status = await call(app.isabelle_heap_status, g)
    check("failed: a build that did not begin deletes nothing", out["state"] == "failed" and any(
        h["session"] == low for h in status["available_heaps"]), out.get("error"))
    await call(app.isabelle_close, x, destroy=True)


async def died():
    """The prover ends; the next call starts another one and checks what is on disk."""
    g = f"k{RUN}"
    t = theory("died/T", "Main")
    await opened(t, g)
    home = f"HOME={os.environ['HOME']}\0".encode()
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            if os.path.basename(os.readlink(f"/proc/{pid}/exe")) == "poly" and home in open(f"/proc/{pid}/environ", "rb").read():
                os.kill(int(pid), signal.SIGKILL)
        except OSError:
            continue
    theory("died/T", "Main", 'lemma "False" by simp\n')
    out = await call(app.isabelle_diagnostic_messages, t)
    check("died: not clean", out.get("state") != "clean", out)
    await expect("died: checked again", t, "errors")
    theory("died/T", "Main")
    await expect("died: repaired", t, "clean")
    await call(app.isabelle_close, t, destroy=True)


run(globals(), ["text", "names", "heap", "unproved", "code", "during", "loaded", "header", "links", "idle", "sessions", "failed"])
