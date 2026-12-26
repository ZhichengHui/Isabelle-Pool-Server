# mcp_servers.lsp — LSP-like MCP server (file-sync workflow)

An MCP server for agent-driven Isabelle development over *files*, in the spirit
of lean-lsp-mcp: tools take a `file_path` (never a session id), the file is
re-synced from disk before every query. Candidate proofs (`isabelle_multi_attempt`) run
in the file's own session as overlay queries at the line's proof state — the file and its
document are never edited; `isabelle_run_code` runs on a scratch session. Built strictly on top of
`PoolAsyncClient` (no server-core edits); needs the Isabelle Pool Server HTTP
server running (`docker compose up -d`, `python -m server.app.main` in the
container, port 8000).

**Positions everywhere are 1-based line/column, UTF-16 columns** (editor/LSP
convention, matching the server's report `range` fields).

## Server instructions and upfront tools

The server sends MCP server instructions (`_INSTRUCTIONS` in `server.py`): what the server
does and the tools behind its key capabilities (incremental checking, `isabelle_multi_attempt`,
sledgehammer and `isabelle_fill_sorries`, `still_running`, inspection). Claude Code's tool
search loads only tool names and server instructions at session start. `isabelle_open`,
`isabelle_diagnostic_messages` and `isabelle_goal` carry `_meta` `anthropic/alwaysLoad`, so
Claude Code loads them upfront; the other tools stay deferred.

## Skill for agents

`skills/isabelle-proof-development/SKILL.md` is a Claude Code skill on developing proofs with this
MCP: locating with `isabelle_diagnostic_messages` and iterating with `isabelle_multi_attempt`, the
order quick attempts → `isabelle_sledgehammer` → `sorry` skeleton with `isabelle_fill_sorries`,
not guessing `metis` calls, a 10-second limit per proof step and what to do on `still_running`,
searching with `isabelle_query`, and running the batch build only as the final check. Install it by copying the directory to `~/.claude/skills/` (or a project's
`.claude/skills/`). It draws on the public `isabelle-proof-development` skill, kappelmann's
`isabelle` skill (isabelle-pide-ai), yonoteam's `proving-with-sorry-skeletons` and AutoCorrode's
`ic2` skill, mapped onto this MCP's tools.

## Sync model (copied buffer)

The MCP never writes files. Per open file it keeps a text cache; **every
file-scoped tool call first re-reads the file from disk**; if the text changed
since the last sync, the new text is pushed via `load_document(report=true)`
(the lean-lsp-mcp `reload_from_disk` analog). If the server evicted the session
(404), the binding is recreated transparently and the file reloaded.

A load waits until every command is processed, at most `..._LOAD_TIMEOUT`. When it
times out, the results of `isabelle_open`, `isabelle_sync` and every file-scoped
tool that are JSON objects get `still_running`: the commands still running (line,
kind, `running_for_s`, the seconds since the command itself began to run, `null` if not known)
and a note. Their results are missing; other commands may be incomplete (PIDE
checks later proofs in parallel, so their errors can still appear). A command that
does not terminate makes every later check of the file wait the full budget until
it is changed. The next call reloads the file even if it is unchanged, so that it
does not answer from the report of the timed-out load.

With a server step time limit (`ISABELLE_STEP_TIME_LIMIT_S`, reported in every
load as `step_time_limit_s`), the server stops a command of the file that runs
longer (its memory guard loop looks every 5 s) and reports it failed with
`error_kind` `step_timeout` and a message at its line, in every later report until
the command changes. PIDE does not run the stopped command again while it and the
text before it are unchanged. Then `still_running` carries no reminders (its note
says when the server stops the command), and `isabelle_multi_attempt` takes the
limit as its default `timeout`. A command of an imported file has a larger limit
(`ISABELLE_IMPORT_STEP_TIME_LIMIT_S`, 300 s); its message in `imported_files` names
the file and the line.

A check whose time ends while the prover is still loading theories from source has
the error `loading N theories from source: ...`; loading goes on, ask again.

**Security**: like the HTTP API it wraps, this server has NO authentication —
the streamable-http transport binds 127.0.0.1 by default; deploy behind a
firewall or SSH tunnel, never expose the port publicly.

## Tools

Lifecycle:
| Tool | What it does |
|---|---|
| `isabelle_open(file_path, task_group?, heap_session?, label?)` | Bind a file to a session (auto-acquired on first use with defaults if not called; released same-dependency-key sessions are reused warm — every sync resets via load_document, so dirty reuse is safe); heap context chosen here. On a file that is open already, another `task_group` or `heap_session` moves it to a new session there, and `moved` says so; if the new heap cannot be used, the file stays open as it was. The acquire passes the file's own header imports as `theories`, so imports beyond `Main` (Complex_Main, `"HOL-Analysis.Derivative"`, …) resolve — see the theories-at-acquire fix |
| `isabelle_close(file_path, destroy?)` | Release the session and unbind. With `destroy=true` (or `ISABELLE_MCP_LSP_CLOSE_DESTROYS=true`) the session is torn down immediately instead of released warm — the sanctioned way to free a multi-GB session; reopening the file rebinds transparently |
| `isabelle_sync(file_path)` | Force a disk→session sync check (normally implicit) |

Memory (see "Memory protocol" below):
| Tool | What it does |
|---|---|
| `isabelle_list_sessions()` | What this MCP holds (open files + warm scratch sessions): idle time, expiry, memory per session (`ref` is display-only) |
| `isabelle_memory_status()` | Server memory state, used/limit, what you hold vs. what others hold, advice |
| `isabelle_release_idle(max_idle_s?)` | Close idle warm scratch sessions; with `max_idle_s > 0` also release idle open files (opt-in: next query reloads) |

Read-only (each syncs first):
| Tool | What it does |
|---|---|
| `isabelle_diagnostic_messages(file_path, severity?)` | Begins with `state`: `clean` (the only one that means proved: this file, its imports and its heap as they are now), `errors`, `still checking` (not a result yet), `outdated` (a file or the heap changed), `incomplete` (a proof or the final `end` is missing, also below the file) or `unknown`; `state_detail` says why and which call helps, `success` is true for `clean` only. Per-command errors/warnings with line/col ranges + status (severity filter: `error`/`warning`) |
| `isabelle_goal(file_path, line)` | Goal state before/after the command that starts at the first non-blank character of `line` (a line inside a command, blank or a comment maps to the command before it); needs `ISABELLE_SHOW_STATES=true` (the default), otherwise the result carries an error instead of empty goals |
| `isabelle_command_at_line(file_path, line)` | The command containing `line` (+ range) |
| `isabelle_proof_state(file_path)` | Tip subgoals / proof_finished / pending_qed |
| `isabelle_source(file_path)` | The source as the prover sees it |
| `isabelle_query(file_path, command, timeout_s?)` | Answers `not_finished` at once while commands of the file or its imports are unfinished; `timeout_s` (60, at most 600) limits the query itself. One read-only query command — `thm`, `term`, `prop`, `typ`, `prf`, `find_theorems`, `find_consts`, `find_*`, any `print_*` (guarded server-side; ML/IO rejected). Returns only the query's own output; runs before the file's final `end` (or after the last command if there is none), so facts of a closed `context`/locale need their qualified name |
| `isabelle_local_facts(file_path)` / `isabelle_global_facts(file_path, limit?)` | Proof-context vs theory-level facts |
| `isabelle_hover_info(file_path, line, column)` | Entity kind + type/statement |
| `isabelle_definition(file_path, line, column)` | Def positions: file targets (heap/distribution sources) or in-node line ranges (entities defined in the file itself) |
| `isabelle_sledgehammer(file_path, line?, subgoal?, timeout_s?)` | Tip goal (no `line`) or positioned at `line` (+subgoal), in the file session: the line of the `sorry` or `by` that has to prove the goal, or of the `lemma`, `have` or `apply` that leaves it; `timeout_s` default 30, capped at 120 (the server withdraws the query 15 s after it) |
| `isabelle_fill_sorries(file_path, timeout_s?, max_total_s?, patience_s?)` | The server runs sledgehammer on every `sorry` of the file (one job per file, `timeout_s` per sorry, `max_total_s` per job) and returns `patched_text` + per-sorry results, ETA and queue position; after `patience_s` (default 240) it returns the partial state with `continuing: true` while the job keeps running server-side |
| `isabelle_fill_status(file_path)` / `isabelle_fill_cancel(file_path)` | Collect a continuing job (same result shape; polling keeps the session alive) / stop it (the step in flight ends within its own budget; proofs found so far stay in `patched_text`) |
| `isabelle_checkpoint(file_path)` / `isabelle_restore(file_path, checkpoint_id)` / `isabelle_rollback(file_path)` | Snapshot machinery on the file session |
| `isabelle_history(file_path)` / `isabelle_last_report(file_path)` | Command history / retained last report |

Scratch execution (never touch the file session; warm pool keyed by
task_group/heap/imports/field, `ISABELLE_MCP_LSP_SCRATCH_POOL_SIZE`):
| Tool | What it does |
|---|---|
| `isabelle_multi_attempt(file_path, line, candidates, timeout?)` | Needs an open file (else `not_open`). Each candidate checked in the FILE'S OWN SESSION (`attempt_tools.py` → `POST /api/v1/sessions/{id}/attempt`): it continues from the state after the last command that ends before `line`, so no session is started and the file before `line` is not checked again; as many candidates run at once as the session has worker threads (`ISABELLE_SESSION_THREADS`, default 4), the rest wait; `timeout` per candidate (default 30 s, server cap 300 s: a larger value runs at the cap and the result carries `timeout_note`). `line` is the first line of the text the candidate REPLACES (it takes the place of that line and every line after it; 1 to the line count + 1, the last value appends after the end of the file, else an error); the result is indented JSON; per-candidate `verdict` (`ok` / `failed` / `timed_out` / `used_sorry` / `prefix_failed` / `error`: the one field to decide on), success/proof_open/pending_qed, `used_sorry` of the candidate itself (`prefix_used_sorry` when the text before `line` has one), `failed` commands with complete error messages (candidate-relative lines; `prefix_failed` for the text before `line`), for an open proof the remaining `subgoals` (the goals as Isabelle prints them, one array element per line), `elapsed_s` (the candidate's own running time) and `cancelled_memory` (stopped by the server's memory guard: the session's ML heap in use exceeded 75% of `--maxheap`, checked every 5 s; verdict `error`; a file command stopped the same way, with no candidates running, carries the guard's error message in the diagnostics and `error_kind: "memory"` in the server's report). Checked on a fresh scratch session instead (as before 2026-11-24, `checked_on` says so) only when `line` is inside a command, in the theory header or after `end`, or the candidate contains `end`, `theory` or a file-loading command |
| `isabelle_run_code(chunk, imports?, task_group?, heap_session?, timeout?)` | Independent snippet on a scratch session (own `theory` header or body of a scratch theory importing `imports`, default Main) |

Scratch sessions (`isabelle_run_code`, the multi_attempt fallback) are started on first use and
kept warm per context (`..._SCRATCH_POOL_SIZE`); none are prepared in advance (the spare
sessions of `scratch_spare.py`, 4 per file, were removed with the move of multi_attempt into the
file session, 2026-11-24).

Heap pool:
| Tool | What it does |
|---|---|
| `isabelle_build_heap(task_group, project, session_name?, replace?)` | `isabelle build -b` the project's top-level .thy files, or a session of its ROOT, into a verified heap. The build runs in the background: the call answers within a minute with `state` (queued, building, built, failed), elapsed time, the theory it works on and the log tail; the same call again goes on waiting for that build. `error` holds every error line. `replace`: take the session name from an older heap of the group. A build without room on the disk is refused before it starts, or fails and leaves nothing behind; the message names the heaps of the group that could be deleted |
| `isabelle_cancel_build(task_group, project, session_name?)` | Stop a queued or running build with all its processes |
| `isabelle_delete_heap(task_group, project, session_name?)` | Delete a heap of the task group with its image, database and logs. Refused while an open file, another heap or a running build uses it; the answer names them and the call that ends each use |
| `isabelle_heap_status(task_group?, project?, session_name?)` | With group and project: the state, the files changed since the build, the live log of a running build and the full manifest (file digests, ROOT text, fingerprint). Each heap has `size_mb`, and `disk` is the free space of the volume the heaps are on. Otherwise: pool listing **plus `available_heaps`** — every base session image on disk (HOL-Analysis, distribution heaps, pool-built), so you can see what sessions can start from before naming `heap_session`/`field` anywhere |

`heap_note`: when imported files were checked from source again although nothing in them or in what
they import changed, for the 3rd time or more and for 60 s or more, the next result names them, with
the count (over all sessions of the server), the seconds, and the exact call: `isabelle_open` on an
up-to-date heap of the task group that has them, else the ROOT and `isabelle_build_heap`. One check gives
one note. Both limits are at the top of `server/app/services/source_checks.py`.

Server endpoints the agent may also want (REST, same server the MCP wraps):
`GET /api/v1/heaps/available` (the raw `available_heaps` listing) and
`POST /api/v1/parse_theory_header {text}` → `{theory_name, imports,
suggested_field}` — the server's canonical header parse (comment-stripped,
header-anchored); use it instead of a local regex so all consumers share one
parser (client wrapper: `async_client.parse_theory_header`).

## Configuration (`ISABELLE_MCP_LSP_*` env vars)

| Var | Default | Meaning |
|---|---|---|
| `..._GYM_URL` | `http://localhost:8000` | Isabelle Pool Server |
| `..._FIELD` / `..._TASK_GROUP` | `HOL` / `default` | session image bindings and scratch sessions start on / default heap task group |
| `..._FIELD_FROM_IMPORTS` | false | start on the image the server's header parse suggests for the file's dotted imports (`suggested_field`: the largest distribution image named) instead of `..._FIELD`; an image the server lacks fails the open until it is built: prebuild the big ones |
| `..._HTTP_TIMEOUT` | 600 | httpx timeout (s) |
| `..._LOAD_TIMEOUT` | 30 | load_document sync budget (s); see `still_running` above |
| `..._ATTEMPT_TIMEOUT` | 30 | default per-candidate time limit of multi_attempt (server cap 300) and run_code budget (s); on the scratch fallback it bounds the whole text |
| `..._MAX_PARALLEL` | 4 | candidates at once on the scratch fallback (in the file session the server decides) |
| `..._SCRATCH_POOL_SIZE` | 4 | warm scratch sessions per context (run_code, multi_attempt fallback) |
| `..._CLOSE_DESTROYS` | false | `isabelle_close` destroys (teardown) instead of warm-releasing |
| `..._FILL_TIMEOUT_S` / `..._FILL_MAX_TOTAL_S` | 30 / 600 | fill_sorries: sledgehammer budget per `sorry` / wall budget per job (server defaults `ISABELLE_FILL_*`) |
| `..._FILL_PATIENCE_S` / `..._FILL_POLL_S` | 240 / 3 | how long `isabelle_fill_sorries` waits before returning `continuing: true` (keep ≤ the MCP client's tool timeout − 60) / poll interval |
| `..._TRANSPORT` | `stdio` | `stdio` or `streamable-http` |
| `..._HOST` / `..._PORT` | `127.0.0.1` / `8849` | streamable-http bind |
| `..._STATELESS_HTTP` | false | streamable-http without MCP session ids: a client needs no re-initialize after a dropped connection or a restart of this process (no tool keeps per-client state) |
| `..._IDLE_RELEASE_S` | 0 | release open files and close warm scratch sessions unused this long (s); for a resident streamable-http server shared by clients that come and go, which never exits and so would otherwise renew an ended client's leases forever (0 = off; a stdio server ends with its client) |

Timing (both MCPs, no `_LSP_` in the name; nothing to configure): every request carries the agent id
`X-Client-Id` (`ISABELLE_MCP_CLIENT_ID`, default `<host>-<random>` drawn once per MCP process), the
tool-call id `X-Call-Id` and the tool name `X-Tool`, so the server's request log
(`ISABELLE_SERVER_REQUEST_LOG`) can be grouped by agent, tool and call. The MCP also appends one JSON
line per tool call (tool, scalar args, total time, outcome, each HTTP request with its round trip and
the server's time) to `ISABELLE_MCP_CALL_LOG`, default `<repo>/logs/mcp-calls.jsonl` (empty = off; a
log that cannot be written is skipped). Tool results are unchanged. The id is per MCP process: with
one stdio MCP per agent it names the agent; a resident streamable-http MCP shared by several clients
gives them all the same id. `evaluation/scripts/call_timing.py` joins the two logs and a Claude Code
transcript.

## Run

```bash
pip install -e ".[mcp]" -e ./client   # from the repo root: MCP SDK (mcp<2) + the async client
PYTHONPATH=. python -m mcp_servers.lsp.app                                   # stdio
ISABELLE_MCP_LSP_TRANSPORT=streamable-http PYTHONPATH=. python -m mcp_servers.lsp.app   # HTTP on :8849
```

Resident on a remote machine (the client reaches it through an ssh port forward): run it once with
`ISABELLE_MCP_LSP_TRANSPORT=streamable-http ISABELLE_MCP_LSP_STATELESS_HTTP=true
ISABELLE_MCP_LSP_IDLE_RELEASE_S=1800` and point the client at `http://127.0.0.1:<forwarded port>/mcp`
(Claude Code: `"type": "http"`). A dropped forward fails only the request in flight; the process and
the files it holds stay, and Claude Code reconnects on its own once the forward is back. Over stdio
through ssh, by contrast, the process ends with the connection and every open file is lost.

## Notes / deferrals (v1)

- Header imports must be qualified heap names for heap-backed files
  (`imports "MySession.Bar"`); bare project-relative names fail the header gate
  (server-side normalization is a documented deferral).
- Scratch sessions are held leased for reuse; they are reclaimed by the
  server's abandoned-lease reaper if the MCP dies.
- No completions / code actions / widgets yet.

## Module layout

`server.py` is the import point for the shared objects (`mcp`, `pool`, `TOOLS`, the `tool` /
`synced_tool` decorators); `app.py` holds the file/scratch/heap tools and `main()`,
`binding.py` what is kept per open file, `check_state.py` the `state` of a check, `attempt_tools.py` isabelle_multi_attempt, `memory_tools.py` the memory tools, `fill_tools.py` the fill_sorries tools. New code imports from `server.py`, not through `app.py`
(which only re-exports for compatibility).

## Memory protocol

The server never evicts a leased session (bindings and scratch sessions are leased — they are
this MCP's to release) and never words advice; it reports **facts**: every 503 body has an
`error` key (`memory_pressure` with the numbers and the sessions involved, `pool_full`,
`gateway_unavailable`), every response carries `X-Memory-State` (ok / warning / critical), and
`GET /api/v1/memory` lists every session's expiry and attributed memory. This server keeps a
**registry** of what it holds (session id and lease stay private; the agent sees a display-only
`ref`), turns a memory 503 into `{"error": "memory_pressure", "your_sessions": [...],
"others": {...}, "advice": [...]}`, and while the server is at warning/critical attaches a
`memory_reminder` to results and closes its idle warm scratch sessions first. Advice, in order:
release what you hold but do not use (`isabelle_release_idle()`, `isabelle_close(file,
destroy=true)`), retry after `retry_after_s`, and — when the memory is held by other clients,
builds, or external pressure — go on with work that needs no prover, and try again later. While it runs, the MCP renews the lease of
every session it holds (`POST /api/v1/sessions/{id}/renew_lease`, every
`ISABELLE_MCP_LSP_LEASE_RENEW_S`, default 60 s), so the server's abandoned-lease rule
(`ISABELLE_MAX_LEASE_AGE`) closes only the sessions of a client that died; warm scratch sessions
are kept however long they are idle and let go on memory pressure. Knob for advice:
`ISABELLE_MCP_LSP_ADVICE_IDLE_S` (default 120 s).

### Sledgehammer on `sorry`s (fill_sorries)

Instead of calling `isabelle_sledgehammer` goal by goal, the agent writes the proof with
`sorry` at every goal it cannot close and calls `isabelle_fill_sorries(file_path)`: the server
locates the `sorry` commands, runs sledgehammer on each one (`max_proofs=1`, one step at a time
per file) and the tool returns `patched_text` with every proved `sorry` replaced (a `by …`
answer verbatim; several single-method answers for a multi-subgoal `sorry` as an `apply` chain
+ `done`), the per-sorry outcomes and the lines still `sorry`. The agent writes the text to the
file and verifies with `isabelle_diagnostic_messages`. The server caps the sledgehammers it runs
by memory tier — 2 at `ok`, 1 at `warning`, none at `critical`, where a job is **parked**
(`parked: true`, `parked_reason`) until the tier drops — and reports a deterministic ETA
(`eta_s.typical` = remaining × 6 s, `eta_s.worst` = remaining × (`timeout_s` + 30) + queue wait)
and the job's `queue_position` (−1 = not queued). The tool waits `ISABELLE_MCP_LSP_FILL_PATIENCE_S`
(240 s; keep it ≤ the MCP client's tool timeout − 60) and then returns the partial state with
`continuing: true`; the job keeps running server-side until `max_total_s` —
`isabelle_fill_status(file_path)` collects it (each poll counts as activity on the session) and
`isabelle_fill_cancel(file_path)` stops it. While a step runs, other tools on the same file
answer `busy`. The ATP processes a step spawns are attributed to the file's session as
`sledgehammer_mb` (the server's `/api/v1/memory` rows; `isabelle_list_sessions` shows it once a
refresh has merged the rows, and `isabelle_memory_status` counts what other clients' running
sledgehammers hold).
