package repl

import isabelle._

/** When each execution of a command runs and ran: from the prover's own status messages
 *  (`running` / `finished`, sent by the evaluation of a command and by each proof forked from
 *  it), the same messages from which PIDE derives that a command is running. PIDE keeps the
 *  start time of the evaluation only (Command_Timings), not of forked proofs. */
object Running_Clock {
  /** `done`: the times before `since` in which it ran, latest first. */
  private case class Run(count: Int, since: Long, done: List[(Long, Long)])
  private val runs = new java.util.WeakHashMap[Session, Map[Document_ID.Generic, Run]]
  /** Executions of texts that are gone are dropped when a session has this many. */
  private val MAX_RUNS = 200000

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
      val now = System.currentTimeMillis()
      val map0 = Option(runs.get(session)).map(_.nn).getOrElse(Map.empty)
      val map =
        if (map0.size < MAX_RUNS || map0.contains(id)) map0
        else {
          val execs = session.get_state().execs
          map0.filter { case (i, r) => r.count > 0 || execs.contains(i) }
        }
      val run0 = map.getOrElse(id, Run(0, now, Nil))
      val run = if (run0.count == 0) run0.copy(since = now) else run0
      val count = (run.count + n) max 0
      val done = if (count == 0) (run.since, now) :: run.done else run.done
      runs.put(session, map + (id -> run.copy(count = count, done = done)))
    }

  private def get(session: Session): Map[Document_ID.Generic, Run] =
    runs.synchronized { Option(runs.get(session)).map(_.nn).getOrElse(Map.empty) }

  /** The times (ms) in which at least one of the executions ran, in order; pauses below
   *  `PAUSE_MS` are not shown. */
  def busy(session: Session, execs: List[Document_ID.Exec]): List[(Long, Long)] = {
    val map = get(session)
    val now = System.currentTimeMillis()
    val times =
      execs.flatMap(map.get).flatMap(r => if (r.count > 0) (r.since, now) :: r.done else r.done)
    times.sorted.foldLeft(List.empty[(Long, Long)]) {
      case ((s, e) :: rest, (s1, e1)) if s1 <= e + PAUSE_MS => (s, e max e1) :: rest
      case (res, t) => t :: res
    }.reverse
  }
  private val PAUSE_MS = 100L

  /** `{running_for_s}`: the seconds since the running command began to run; empty when the
   *  start is not known. */
  def json(session: Session, state: Document.State, version: Document.Version, command: Command
  ): JSON.Object.T = {
    val execs =
      scala.util.Try(state.the_assignment(version).get(command.id)).toOption.getOrElse(Nil)
    val map = get(session)
    execs.flatMap(map.get).filter(_.count > 0).map(_.since).minOption match {
      case None => JSON.Object.empty
      case Some(since) =>
        val ms = (System.currentTimeMillis() - since) max 0
        JSON.Object("running_for_s" -> (ms / 100) / 10.0)
    }
  }
}
