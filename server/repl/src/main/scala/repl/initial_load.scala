package repl

import scala.language.unsafeNulls

import isabelle._

/** The theories a new session starts with (its imports). Those that are not in the image are
 *  checked from source, and a proof there may not end: the load is stopped after `limit`, and
 *  the error names the files that were not finished and what was running in them, so that the
 *  caller learns it from the answer instead of waiting for the budget of the whole start. */
object Initial_Load {
  /** ISABELLE_SESSION_IMPORTS_TIMEOUT_S: seconds for the check of the imports (0 = no limit). */
  private val limit: Time =
    Time.seconds(sys.env.get("ISABELLE_SESSION_IMPORTS_TIMEOUT_S").flatMap(_.trim.toDoubleOption)
      .getOrElse(120.0))

  /** server/app/errors.py recognizes this text. */
  private val NOT_FINISHED = "Session imports not finished"
  private val MAX_LISTED = 5

  def apply(session: Headless.Session, theories: List[String]): Unit = {
    val deadline = Time.now() + limit
    def expired: Boolean = limit > Time.zero && Time.now() > deadline
    val progress = new Progress {
      override def stopped: Boolean = super.stopped || expired
    }
    try session.use_theories(theories, progress = progress)
    catch {
      case exn: Throwable if Exn.is_interrupt(exn) && expired =>
        val open =
          try unfinished(session)
          catch {
            case not_ready: Stable_Snapshot.Not_Ready =>  // nothing is known of the files yet
              error(s"$NOT_FINISHED after ${limit.seconds.toInt} s: ${not_ready.getMessage}")
          }
        // a shared prover goes on living: take back what nobody else needs
        val (purged, _) = session.resources.purge_theories(Some(open.map(_._1)))
        session.update(Document.Blobs.empty, purged.flatMap(File_Sync.clear_edits(session, _)))
        error(s"$NOT_FINISHED after ${limit.seconds.toInt} s: " +
          open.sortBy(_._2.isEmpty).take(MAX_LISTED).map { case (name, running) =>
            name.node + (if (running.isEmpty) "" else running.mkString(" (running: ", ", ", ")"))
          }.mkString("; ") + (if (open.length > MAX_LISTED) s"; ${open.length} files in all" else ""))
    }
  }

  /** The theory files with commands left to run, and those that are running ("line N: by"). */
  private def unfinished(session: Headless.Session): List[(Document.Node.Name, List[String])] = {
    val version = Stable_Snapshot.await(session).version
    val state = session.get_state()
    (for {
      name <- version.nodes.topological_order.iterator
      node = version.nodes(name)
      commands = node.commands.toList.filterNot(_.is_ignored)
        .map(command => (command, File_Sync.status(state, version, command)))
      if commands.exists { case (_, s) => s == "running" || s == "unprocessed" }
    } yield (name, commands.collect { case (command, "running") =>
      s"line ${node.command_start_line(command).getOrElse(1)}: ${command.span.name}"
    }.take(MAX_LISTED))).toList
  }
}
