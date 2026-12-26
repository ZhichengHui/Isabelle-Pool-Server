---
name: isabelle-proof-development
description: Rules for developing Isabelle/HOL proofs with the Isabelle Pool Server MCP (the isabelle_* tools of the isabelle-pool-server MCP server). Use whenever you write or repair proofs in a .thy file through that MCP.
---

# Proof development with the Isabelle Pool Server MCP

## Tools

Load a tool with ToolSearch when a rule calls for it; its description says how to call it.

| Tool | Use it to |
|---|---|
| `isabelle_open` | bind the file to an Isabelle session (once per file) |
| `isabelle_diagnostic_messages` | re-check the file after an edit: `state` first (only `clean` means proved; `state_detail` says why it is not), then errors, warnings, `still_running` |
| `isabelle_goal` | read the goals before and after the command at a line |
| `isabelle_multi_attempt` | test candidate steps at a line in the file's own session, from the proof state there and without changing the file; reports for each a `verdict` and the goals it leaves |
| `isabelle_sledgehammer` | search a proof of a goal with external provers |
| `isabelle_fill_sorries`, `isabelle_fill_status` | run sledgehammer on every `sorry` of the file on the server; collect a running job |
| `isabelle_query` | run `find_theorems`, `find_consts`, `thm`, `term`, … on the file |

## Heaps

A file's session starts on one heap: the one you open the file on (`heap_session`), or else the
default image. Every theory the file imports, directly or indirectly, that this heap does not
contain is checked from source each time the file is opened, and again after it changes. The
server builds no heap on its own: which theories go into a heap is your decision.

- Decide for the short term. A theory you will not change during your next several checks belongs
  in the heap, even if you expect to change it later: every session you start until then is spared
  checking it again. Give the heap's theories their own directory with a ROOT file, build it with
  `isabelle_build_heap` (it answers within a minute; while `state` is `building` or `queued`, go on
  with other work and call it again later), import them qualified (`"<Session>.<Theory>"`), and open the files that use
  them on it (`heap_session`).
- Keep only the theories you are changing now, or are about to change, out of the heap. They are
  checked in the file's session, where an edit re-checks only what follows it.
- When you are about to change a theory of the heap, move it (and the theories of the heap that
  import it) out and rebuild the heap once; do not rebuild the heap after every edit. When the
  theories you were changing are done for now, move them in and rebuild it once. The heap follows
  what you are working on, not what is final.
- A file whose open takes more than a minute, or whose start times out, imports large theories
  that no heap contains: put those you will not touch in the next checks into a heap.
- When theories you import were checked from source again although nothing in them changed, and
  this took a minute or more, the next result says so in `heap_note`: which files, for the
  how-manieth time, how many seconds, and the call that opens the file on a heap that has them, or
  the ROOT and the call that build one. Do that at once: until then every new session checks them
  again.
- `isabelle_open` with another `heap_session` or `task_group` moves a file that is open already
  (`moved` in the answer); no `isabelle_close` is needed before it.
- Heaps take disk space. `isabelle_heap_status` shows the size of each heap (`size_mb`) and the free
  space of their volume (`disk`). A rebuild replaces the old files of a heap; a heap you no longer
  use stays until you delete it with `isabelle_delete_heap`. A build without room is refused, or
  fails and removes what it wrote; its message names the heaps that could go.

## Rules

1. `isabelle_open` the file. After every edit, check it with `isabelle_diagnostic_messages`. After
   an edit of a project theory the file imports, the next call reopens the file with the new version
   by itself (its result says so in `heap_note`): do not close and reopen the file yourself.
2. Read the goal a step must prove with `isabelle_goal` (`goals_before` at the step's own line, not at the `qed` or `done` after it).
3. Test a step with `isabelle_multi_attempt` before writing it into the file as part of the proof:
   a step that does not finish blocks every later check and query of the file. `line` is the first
   line the candidate replaces. A candidate passes when its `verdict` is `ok`; `proof_open` only means
   the proof continues, and `pending_qed` that its goals are closed and only the closing `qed` or
   `done` is missing. Sledgehammer suggestions and structural commands (`proof`, `case`,
   `have … sorry`, `next`, `qed`) need no test. To explore the goals a method leaves, you may also
   write the method followed by `sorry` into the file and read them with `isabelle_goal`; check the
   file right after, and treat the method like any step under rules 4 and 5. Give all the candidates for one position in
   one call: they run in parallel (4 at once, the others wait). Give a `line` where a command
   starts, below the theory header, and candidates without `end`: otherwise they are checked on a
   fresh session instead (the result's `checked_on` says so), which takes much longer.
4. A step must finish within 10 seconds (`timeout` 10), unless the project's skill sets another limit.
   When the server has a step time limit, that is the limit: it stops a command of the file that
   runs longer and reports it as an error (`error_kind` `step_timeout`), and
   `isabelle_multi_attempt` uses it as its default `timeout`.
5. A result with `still_running` means a command is still running after the 30 s a check waits.
   With a server step time limit, check again: the command either finishes or the server stops it.
   `running_for_s` is the time since that command itself began to run: a small number means the
   file is long, not that the step is slow. Without a limit: while `running_for_s` is below the step's limit (rule 4), check again; once it
   exceeds the limit, replace the step at the smallest listed line with a tested alternative or
   `sorry` and check again, before anything else. A command the server stopped (its error says the
   step time limit or the memory guard stopped it) and a candidate with `cancelled_memory` are
   failed steps: replace them like any failed step, never retry them unchanged. A stopped command
   runs again, up to the limit, after every change of the file: replace it at once.
6. A proof is done when `isabelle_diagnostic_messages` reports `state: clean`, and only then: the file
   on disk and everything it imports, heaps included, was checked to its final `end` without an
   error, and nothing was left out or made without a proof. With any other `state`, do what
   `state_detail` says. Never build a heap with `quick_and_dirty` or `skip_proofs`, and put no
   theory with a `sorry` into one: no file on it becomes `clean`. Then run the task's batch build once, saving its output
   with `tee`. Use a batch build only for this final check and, when a change reaches many theories,
   to list all their errors at once (then fix them all before building again); never to test a single
   change. Read the log of the build you started. The batch build reports errors but not the output of commands such as
   `thm_oracles`; read that with `isabelle_query`, naming each theorem as the theory knows it: qualified
   by its locale or named context (`Ctx.thm`), otherwise the result is `Undefined fact`. An output
   of `oracles:` with nothing after it means the theorem uses no oracle.

## Finding a step

For goals of a domain that has its own skill or worked examples (such as a program logic), follow
those first. Otherwise, in this order:

1. `isabelle_multi_attempt` with `simp`, `auto`, `blast`, `force`, `fastforce`, adding the facts you
   know are relevant.
2. `isabelle_sledgehammer`, started together with step 1 when those methods do not obviously close
   the goal; for many goals, `isabelle_fill_sorries`. Not for structural errors (a missing case
   name, a renamed rule, a pattern that no longer matches): read the goal and fix the proof's
   structure. Prefer a `simp`, `auto` or `fastforce` suggestion over `metis`, and
   `metis` over `smt`.
3. A `sorry` skeleton: write the proof's structure (cases, induction, intermediate `have`s or
   lemmas) with `sorry` at the leaves, check it, and run `isabelle_fill_sorries` on it. Split the
   leaves that remain and repeat; leave a leaf that survives two splits as `sorry` and report its
   line and goal.

## Searching

- Use `isabelle_query` with `find_theorems` and `find_consts`; write pattern variables as `?x` or `_`.
- These commands see only the theories the file imports; search others with `grep`.
- Before writing a helper lemma, `grep` the imported theories and the project for an existing one.

## Style

- Pass rules by name (`simp add:`, `intro:`, a method's rule options); add no attributes such as
  `[simp]` and no `declare`.
- Follow the proof style of the surrounding proofs.
