package repl

import scala.language.unsafeNulls

import isabelle._

/** The document once the prover has taken over the last edit (`Session.await_stable_snapshot`),
 *  within a time limit. When an edit loads many theories from source, taking it over needs
 *  minutes; without a limit the call that waits for it keeps its session's only worker, and every
 *  later call of the session waits behind it. */
object Stable_Snapshot {
  /** The limit passed; the message says what the prover is loading. */
  final class Not_Ready(message: String) extends Exn.User_Error(message)

  /** For waits outside `within`: below the time Python waits for a call by default (30 s). */
  private val DEFAULT_MS = 20000L
  /** After the deadline of `within`, for an edit made meanwhile by another file of the prover. */
  private val GRACE_MS = 2000L
  private val MAX_LISTED = 5

  private val deadline = new ThreadLocal[Option[Long]] {
    override def initialValue: Option[Long] = None
  }
  private val loading = new java.util.WeakHashMap[Session, List[String]]

  private def with_deadline[A](time: Long)(body: => A): A = {
    val old = deadline.get
    deadline.set(Some(time))
    try body finally deadline.set(old)
  }

  /** Run `body` with the request's limit for all its waits together. */
  def within[A](budget_ms: Long)(body: => A): A =
    with_deadline(System.currentTimeMillis() + budget_ms)(body)

  /** For cleaning up, which must not stop half-way. */
  def unlimited[A](body: => A): A = with_deadline(Long.MaxValue)(body)

  /** Record the theories an edit loads from source. */
  def set_loading(session: Session, theories: List[String]): Unit =
    if (theories.nonEmpty) loading.synchronized {
      loading.put(session, (Option(loading.get(session)).getOrElse(Nil) ::: theories).distinct)
    }

  /** What the prover is loading, when it has not taken over the last edit. */
  def pending(session: Session): Option[String] =
    if (!session.snapshot().is_outdated) None
    else Some(loading.synchronized { Option(loading.get(session)) } match {
      case Some(names) =>
        s"loading ${names.length} theories from source: " + names.take(MAX_LISTED).mkString(", ") +
          (if (names.length > MAX_LISTED) ", ..." else "") +
          ". This goes on in the background: ask again later"
      case None => "the prover has not taken over the last edit yet: ask again later"
    })

  def await(session: Session): Document.Snapshot = {
    val start = System.currentTimeMillis()
    val limit = deadline.get match {
      case Some(time) => time max (start + GRACE_MS)
      case None => start + DEFAULT_MS
    }
    var snapshot = session.snapshot()
    while (snapshot.is_outdated) {
      if (System.currentTimeMillis() > limit) pending(session).foreach(msg => throw new Not_Ready(msg))
      session.output_delay.sleep()
      snapshot = session.snapshot()
    }
    loading.synchronized { loading.remove(session) }
    snapshot
  }
}
