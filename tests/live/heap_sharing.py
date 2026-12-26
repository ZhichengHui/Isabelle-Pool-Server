"""Live check of poly_unshared.sh: heaps written with and without Isabelle's sharing pass.

Not collected by pytest. About a minute; needs an own, empty HOME with the image HOL readable:
    HOME=EMPTY_DIR python tests/live/heap_sharing.py /path/to/isabelle DIR
Builds a small session with Isabelle alone, with the script, and with the script at limit 0 (as for
a large session), and on each heap a second one. The step must be left out only in the second case,
and the three heaps must hold the same facts with the same oracles."""
import re
import subprocess
import sys
from pathlib import Path

ISABELLE, DIR = sys.argv[1], Path(sys.argv[2]).resolve()
SCRIPT = Path(__file__).parents[2] / "server/app/services/poly_unshared.sh"
SHARE = "ML_Heap.share_common_data ()"
FAILED = []

A = """theory A imports Main begin
datatype t = L nat | B t t | C "t list"
fun f where "f (L n) = n" | "f (B x y) = f x + f y" | "f (C xs) = sum_list (map f xs)"
lemma l: "f (B (L 1) (L 2)) = 3" by simp
lemma s: "f x = 0" sorry
end
"""
B = 'theory B imports "S1.A" begin\nlemma "f (C [L 4]) = 4" by simp\nlemma w: "f x = f y" by (simp add: s)\nend\n'
# in a theory of a third session, on top of both heaps
DUMP = """theory Dump imports "S2.B" begin
ML \\<open>
  Build.all_theories () |> filter (fn n => exists (fn s => String.isPrefix (s ^ ".") n) SESSIONS) |> sort_strings
  |> map (fn n =>
    let
      val thy = Build.get_theory n;
      val facts = Facts.dest_static false (map Global_Theory.facts_of (Theory.parents_of thy)) (Global_Theory.facts_of thy)
        |> map (apsnd (map (Global_Theory.transfer_theories thy))) |> sort (fast_string_ord o apply2 #1);
      fun oracles ths = sort_distinct fast_string_ord (map (#1 o #1) (Thm_Deps.all_oracles ths));
      fun digest f = Message_Digest.rep (SHA1.digest (implode (map f facts)));
      fun enc t = YXML.string_of_body (Term_XML.Encode.term_raw t);
    in cat_lines ([n, "facts " ^ string_of_int (length facts),
      "propositions " ^ digest (fn (a, ths) => a ^ implode (map (fn th => implode (map enc (Thm.prop_of th :: Thm.hyps_of th))) ths)),
      "axioms " ^ Message_Digest.rep (SHA1.digest (implode (map (fn (a, t) => a ^ enc t)
        (sort (fast_string_ord o apply2 #1) (filter (String.isPrefix (Context.theory_base_name thy ^ ".") o #1) (Theory.all_axioms_of thy))))))] @
      (facts |> map_filter (fn (a, ths) => case oracles ths of [] => NONE | os => SOME (a ^ " uses " ^ commas os)))) ^ "\\n"
    end) |> implode |> File.write (Path.explode "FILE")
\\<close>
end
"""


def check(name, ok, detail=""):
    print("PASS" if ok else "FAIL", name, detail, flush=True)
    if not ok:
        FAILED.append(name)


def run(*args):
    return subprocess.run([ISABELLE, *args], capture_output=True, text=True, check=False)


def case(name, script):
    """Both sessions built with `script`: their facts, whether sharing ran, the size of the images."""
    d = DIR / name
    (d / "b").mkdir(parents=True)
    (d / "c").mkdir()
    (d / "ROOT").write_text("session S1 = HOL +\n  options [quick_and_dirty]\n  theories A\n"
                            'session S2 in "b" = S1 +\n  theories B\n'
                            'session S3 in "c" = S2 +\n  theories Dump\n')
    (d / "A.thy").write_text(A)
    (d / "b/B.thy").write_text(B)
    (d / "c/Dump.thy").write_text(DUMP.replace("FILE", str(d / "facts")).replace("SESSIONS", '["S1", "S2"]'))
    shared = d / "shared"  # one character for each run of the pass
    options = []
    if script:
        spy = d / "spy.sh"
        quote = '\\"'  # inside a double-quoted string of the script
        text = script.replace(SHARE + " else", f"(File.append (Path.explode {quote}{shared}{quote}) {quote}x{quote}; {SHARE}) else")
        spy.write_text(text)
        options = ["-o", f"process_policy=bash {spy}"]
    out = run("build", "-b", "-c", "-v", *options, "-d", str(d), "S2")
    check(f"{name}: both heaps built", out.returncode == 0, out.stdout[-600:] if out.returncode else "")
    # judged by the plain command, as the server does before it opens a session
    now = run("build", "-n", "-b", "-d", str(d), "S2")
    check(f"{name}: up to date without the option", now.returncode == 0)
    top = run("build", "-d", str(d), "S3")
    check(f"{name}: a session on both heaps", top.returncode == 0, top.stdout[-600:] if top.returncode else "")
    facts = (d / "facts").read_text().splitlines()
    heaps = Path(run("getenv", "-b", "ISABELLE_HEAPS").stdout.strip())
    sizes = {p.name: p.stat().st_size for p in heaps.glob("*/S[12]")}
    print(f"     {name}: {len(facts)} lines of facts, images {sizes}, sharing ran {len(shared.read_text()) if shared.exists() else 0} times")
    return facts, len(shared.read_text()) if shared.exists() else 0


text = SCRIPT.read_text()
plain, _ = case("plain", None)
small, n_small = case("small", text)
large, n_large = case("large", re.sub(r"(?m)^LIMIT=\d+$", "LIMIT=0", text))
check("a small heap is written without sharing", n_small == 0, str(n_small))
check("a large heap is written with sharing", n_large == 2, str(n_large))
check("the export sees the sorry and what uses it", {"A.s uses Pure.skip_proof", "B.w uses Pure.skip_proof"} <= set(plain))
check("the same facts and oracles", plain == small == large)
sys.exit(1 if FAILED else 0)
