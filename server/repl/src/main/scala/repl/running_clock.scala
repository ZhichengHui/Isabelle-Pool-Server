package repl

import isabelle._

/** Since when each execution of a command is running: from the prover's own status messages
 *  (`running` / `finished`, sent by the evaluation of a command and by each proof forked from
 *  it), the same messages from which PIDE derives that a command is running. PIDE keeps the
 *  start time of the evaluation only (Command_Timings), not of forked proofs. */
object Running_Clock {
  private case class Run(count: Int, since: Long)
  private val runs = new java.util.WeakHashMap[Session, Map[Document_ID.Generic, Run]]

  /** Follow the session's messages (once, at session creation). */
  def attach(session: Session): Unit =
    session.all_messages += Session.Consumer[Prover.Message]("ips_running_clock") {
      case output: Prover.Output if output.is_status =>
        for {
          id <- Position.Id.unapply(output.properties)
          case XML.Elem(Markup(name, _), _) <- output.body
        } {
          if (name == Markup.RUNNING) change(session, id, 1)
          else if (name == Markup.FINISHED) change(session, id, -1)
        }
      case _ =>
    }

  private def change(session: Session, id: Document_ID.Generic, n: Int): Unit =
    runs.synchronized {
      val map = Option(runs.get(session)).map(_.nn).getOrElse(Map.empty)
      val run = map.getOrElse(id, Run(0, System.currentTimeMillis()))
      val count = run.count + n
      runs.put(session, if (count <= 0) map - id else map + (id -> run.copy(count = count)))
    }

  /** `{running_for_s}`: the seconds since the running command began to run; empty when the
   *  start is not known. */
  def json(session: Session, state: Document.State, version: Document.Version, command: Command
  ): JSON.Object.T = {
    val execs =
      scala.util.Try(state.the_assignment(version).get(command.id)).toOption.getOrElse(Nil)
    val map = runs.synchronized { Option(runs.get(session)).map(_.nn).getOrElse(Map.empty) }
    execs.flatMap(map.get).map(_.since).minOption match {
      case None => JSON.Object.empty
      case Some(since) =>
        val ms = (System.currentTimeMillis() - since) max 0
        JSON.Object("running_for_s" -> (ms / 100) / 10.0)
    }
  }
}
