package repl

import isabelle._

/** Memory guard support (efficiency plan stage D2): the ML heap of a session read
 *  WITHOUT the prover's worker farm, and the cancellation of the file's running
 *  commands. Both may be called from any thread; neither waits for the session's
 *  worker queue on the Python side nor for a worker thread of the prover.
 *
 *  The heap figures come from Isabelle's own runtime statistics: every PIDE session
 *  starts a monitor process (ML_Statistics.Handler, a service of the distribution)
 *  that reads the prover's statistics from outside (`--exportstats`,
 *  PolyML.Statistics.getRemoteStats) every 0.5 s and posts them on
 *  `session.runtime_statistics`. [[Heap_Watch]] keeps the latest post of each
 *  session. The overlay probe (`mem_stats`, Backend_Probes) needs a worker of the
 *  prover, which candidates or a long command may occupy. */
object Heap_Watch {
  private val latest = new java.util.WeakHashMap[Session, (Long, Properties.T)]

  /** Subscribe to the session's runtime statistics (once, at session creation). */
  def attach(session: Session): Unit =
    session.runtime_statistics += Session.Consumer[Session.Runtime_Statistics]("ips_heap_watch") {
      stats => latest.synchronized { latest.put(session, (System.currentTimeMillis(), stats.props)) }
    }

  def get(session: Session): Option[(Long, Properties.T)] =
    latest.synchronized { Option(latest.get(session)).map(_.nn) }

  val KEYS: List[String] =
    List("size_heap", "size_heap_free_last_GC", "size_heap_free_last_full_GC",
      "full_GCs", "partial_GCs", "now")
}

trait Backend_Memory { this: ReplBackend =>

  /** The latest runtime statistics of this session's ML process, one `key=value`
   *  line each (Heap_Watch.KEYS, in bytes / counts) plus `age_ms` (how long ago the
   *  monitor posted them). Empty when nothing was posted yet. */
  def ml_heap(): String =
    Heap_Watch.get(repl_session.pide_session) match {
      case None => ""
      case Some((at, props)) =>
        val lines = Heap_Watch.KEYS.flatMap(k => Properties.get(props, k).map(v => k + "=" + v))
        (("age_ms=" + (System.currentTimeMillis() - at)) :: lines).mkString("\n")
    }

  private case class Running(command: Command, execs: List[Document_ID.Exec], json: JSON.Object.T)

  /** The commands of the file shown and of the imported files synced with it (File_Sync) that are
   *  running now, also those that have reported an error already, and also while the file is being
   *  synced. `json` is `{id, line, kind}` (`id` the PIDE command id, the same when the command is
   *  run again after an edit before it; `line` its 1-based start line), with `file` for a command
   *  of an imported file. */
  private def running(): List[Running] = {
    val state = repl_session.pide_session.get_state()
    val shown = repl_session.shown_node
    for {
      node <- repl_session.checked_nodes
      snapshot = state.snapshot(node)
      active = snapshot.node.commands.iterator.filter(command =>
        scala.util.Try(state.command_status(snapshot.version, command)).toOption
          .exists(s => s.is_running && !s.is_canceled)).map(_.id).toSet
      if active.nonEmpty
      assignment = scala.util.Try(state.the_assignment(snapshot.version)).toOption
      (command, start_line, _) <- Backend_Attempts.command_lines(snapshot)
      if active(command.id)
    } yield Running(command, assignment.map(_.get(command.id)).getOrElse(Nil),
      JSON.Object("id" -> command.id, "line" -> start_line, "kind" -> command.span.name) ++
        (if (shown.contains(node)) JSON.Object.empty else JSON.Object("file" -> node.node)))
  }

  /** `REPL.cancel_exec` (REPL.ML) on each exec of the commands; PIDE then marks them failed with
   *  an interrupt. JSON array of the commands cancelled. */
  private def cancel(commands: List[Running]): String = {
    val cancelled = commands.filter(_.execs.nonEmpty)
    for (c <- cancelled; id <- c.execs)
      repl_session.pide_session.protocol_command("REPL.cancel_exec", Document_ID.encode(id))
    JSON.Format(cancelled.map(_.json))
  }

  /** Cancel every running command (memory guard). */
  def cancel_running_commands(): String = cancel(running())

  /** The running commands: JSON array of `{id, execs, line, kind}` and `file` (see `running`);
   *  `execs` are the ids of the current executions, new for every run. Read-only; used by the
   *  server's step time limit (memory_guard.py), which times each run by its execs. */
  def running_commands(): String =
    JSON.Format(running().map(c => c.json + ("execs" -> c.execs)))

  /** Cancel those of the running commands that have the given ids (comma-separated PIDE command
   *  ids). A command that is not running (any more) is left alone. */
  def cancel_commands(ids: String): String = {
    val wanted: Set[Long] = space_explode(',', ids).flatMap(x => Value.Long.unapply(x)).toSet
    cancel(running().filter(c => wanted(c.command.id)))
  }
}
