"""Configuration for the Isabelle Pool Server LSP-like MCP server (all via env, prefix ISABELLE_MCP_LSP_)."""
from __future__ import annotations

from ..common.config import env_bool, env_float, env_int, env_str

_P = "ISABELLE_MCP_LSP_"


class Config:
    # Where the running Isabelle Pool Server lives.
    GYM_URL: str = env_str(_P, "GYM_URL", "http://localhost:8000")
    DEFAULT_FIELD: str = env_str(_P, "FIELD", "HOL")
    # File bindings and scratch sessions start on the session image the
    # server's header parse suggests for the file's dotted imports
    # (`suggested_field` of POST /parse_theory_header: the largest distribution
    # image named) instead of DEFAULT_FIELD. A file importing
    # "HOL-Computational_Algebra.Computational_Algebra" then starts on that
    # image (seconds) rather than loading its theories from source into the
    # HOL image (minutes; isabelle_open used to time out). An image the server
    # does not have fails the acquire (build it first: isabelle_build_heap); prebuild the
    # big ones (`deploy/setup.sh --build-heaps`). Opt-in.
    FIELD_FROM_IMPORTS: bool = env_bool(_P, "FIELD_FROM_IMPORTS", False)
    # Session-qualified imports of the file's own project (project_sessions.py).
    PROJECT_SESSIONS: bool = env_bool(_P, "PROJECT_SESSIONS", True)
    # Let the server switch to an up-to-date image that already contains the imported theories
    # (POST /api/v1/select_field, server/app/services/image_select.py).
    SELECT_FIELD: bool = env_bool(_P, "SELECT_FIELD", True)
    DEFAULT_TASK_GROUP: str = env_str(_P, "TASK_GROUP", "default")
    # The server runs one prover per task group (its ISABELLE_SHARED_PROVER_PER_GROUP): scratch
    # theories get names unique to their session (scratch_names.py). Set both together.
    SHARED_PROVER: bool = env_bool(_P, "SHARED_PROVER", False)

    # A file and all the theories it imports from source are one document synced from disk
    # (File_Sync, file_sync.scala): an edit of any of them checks again only what it affects,
    # and results cover the imported files. Off: imports are loaded when a file is opened, and
    # a change of one reopens the file on a new session (import_watch.py).
    MULTI_FILE: bool = env_bool(_P, "MULTI_FILE", False)

    # httpx timeout for the underlying client. Longer than every wait the server does inside a
    # request (its session start budget, ISABELLE_TIMEOUT_SESSION_CREATE, is 300 s), so the
    # server's own answer (e.g. session_start_timeout) arrives instead of a client timeout; heap
    # builds do not count: they run in the background and the server answers within 45 s.
    HTTP_TIMEOUT: float = env_float(_P, "HTTP_TIMEOUT", 720.0)
    # The longest a tool call waits for its file to be open and checked (opening.py). After it the
    # call answers `still_opening` with what the file waits for; opening goes on in the background.
    # A call that saw an earlier open end has the time of one check (LOAD_TIMEOUT + 15 s) after it.
    OPEN_WAIT: float = env_float(_P, "OPEN_WAIT", 60.0)
    # Wall budget (s) for load_document syncs.
    LOAD_TIMEOUT: float = env_float(_P, "LOAD_TIMEOUT", 30.0)
    # Elapsed seconds at which a long-running command or a timed-out attempt is reminded in the
    # tool result (reminders.py): comma-separated, ascending; empty turns the reminders off.
    REMINDER_S: str = env_str(_P, "REMINDER_S", "30,120,300,600")
    # Default time limit (s) of each isabelle_multi_attempt candidate (the server caps it at 300)
    # and of isabelle_run_code. On the scratch-session fallback of multi_attempt it bounds the
    # whole text (the file before `line` is checked there again).
    ATTEMPT_TIMEOUT: float = env_float(_P, "ATTEMPT_TIMEOUT", 30.0)

    # Concurrency cap for the scratch-session fallback of multi_attempt (in the file session
    # the server decides: as many candidates at once as the session has worker threads).
    MAX_PARALLEL: int = env_int(_P, "MAX_PARALLEL", 4)
    # Scratch sessions (isabelle_run_code and the multi_attempt fallback) kept per context
    # (task_group, heap, imports, field); started on first use, reused across calls — each
    # use is a load_document reset. None are prepared in advance.
    SCRATCH_POOL_SIZE: int = env_int(_P, "SCRATCH_POOL_SIZE", 4)
    # Max seconds a caller waits for a scratch slot once the pool is at its cap
    # (a legitimate wait is one other candidate's verification); expiry raises a
    # clear error instead of hanging forever (Bug 17 / audit MCP-1).
    SCRATCH_WAIT_TIMEOUT: float = env_float(_P, "SCRATCH_WAIT_TIMEOUT", ATTEMPT_TIMEOUT + 60.0)

    # Every session this MCP holds (open files and scratch sessions) has its
    # lease renewed this often while the MCP runs (lease_renewal.py), so the
    # server's abandoned-lease rule (ISABELLE_MAX_LEASE_AGE) closes only sessions
    # of a client that died. Keep it well below that age. 0 disables. Warm
    # scratch sessions are let go on memory pressure (warning/critical reminder)
    # or isabelle_release_idle, not after an idle time.
    LEASE_RENEW_S: float = env_float(_P, "LEASE_RENEW_S", 60.0)
    # A held session counts as "idle" for memory advice and reminders after
    # this many seconds without a tool call.
    ADVICE_IDLE_S: int = env_int(_P, "ADVICE_IDLE_S", 120)

    # When true, isabelle_close destroys the session (immediate teardown,
    # freeing memory) instead of the default warm release back to the pool.
    # The per-call `destroy` argument on isabelle_close overrides this.
    CLOSE_DESTROYS: bool = env_bool(_P, "CLOSE_DESTROYS", False)

    # fill_sorries (plan 2026-10-18 §1.5): per-sorry sledgehammer budget and the
    # job's wall budget (server-side defaults ISABELLE_FILL_TIMEOUT_S / _MAX_TOTAL_S);
    # how long isabelle_fill_sorries waits before returning the partial state with
    # `continuing: true` — keep PATIENCE_S <= the MCP client's tool timeout - 60 —
    # and the poll interval (each poll touches the registry).
    FILL_TIMEOUT_S: int = env_int(_P, "FILL_TIMEOUT_S", 30)
    FILL_MAX_TOTAL_S: float = env_float(_P, "FILL_MAX_TOTAL_S", 600.0)
    FILL_PATIENCE_S: float = env_float(_P, "FILL_PATIENCE_S", 240.0)
    FILL_POLL_S: float = env_float(_P, "FILL_POLL_S", 3.0)

    # Transport: "stdio" (local) or "streamable-http" (remote).
    TRANSPORT: str = env_str(_P, "TRANSPORT", "stdio")
    HOST: str = env_str(_P, "HOST", "127.0.0.1")
    PORT: int = env_int(_P, "PORT", 8849)
    # streamable-http only: serve every request on its own, without an MCP session id
    # (no tool uses per-client state). A client then needs no re-initialize when the
    # connection or this process restarts: its next request simply works.
    STATELESS_HTTP: bool = env_bool(_P, "STATELESS_HTTP", False)

    # A resident MCP (streamable-http, shared by many clients that come and go) never
    # exits, so "the MCP died, its leases lapse" no longer frees what an ended client
    # left open. With this > 0, a background task releases every open file and closes
    # every warm scratch session not used for this many seconds (idle_release.py);
    # the next file-scoped call reopens a released file. 0 disables (stdio default:
    # there the process ends with its client).
    IDLE_RELEASE_S: float = env_float(_P, "IDLE_RELEASE_S", 0.0)
