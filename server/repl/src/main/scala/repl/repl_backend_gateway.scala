package repl

import isabelle._
import py4j.GatewayServer
import scala.jdk.CollectionConverters._

/** JVM entrypoint of the shared gateway: `Gateway_App.main` starts the Py4J
 *  GatewayServer (launched by repl_backend_gateway.py via `isabelle scala`),
 *  and [[ReplBackendGateway]] is the factory object Python calls to obtain
 *  [[ReplBackend]] instances — one per HTTP-server session, all in this ONE
 *  JVM. Shared infrastructure serving both MCP workflows. */
object ReplBackendGateway {
  /** Functional liveness probe for the "Timer already cancelled" wedge
   *  (docs/ISSUES.md Bug 9): schedule a no-op on the JVM-global Event_Timer.
   *  A wedged timer throws IllegalStateException at schedule time, so this
   *  answers false instead of 500ing — letting the Python side distinguish
   *  a wedged-but-alive JVM from a healthy one and trigger crash recovery. */
  def alive(): Boolean =
    fatal.isEmpty &&
    (try { Event_Timer.request(new Console_Logger(), isabelle.Time.now()) { () }; true }
     catch { case _: IllegalStateException => false })

  /* Fatal JVM errors.

     A thread that dies of an OutOfMemoryError leaves its session broken for good:
     when it is `Isabelle.Session.manager`, the session can neither work nor be
     stopped normally. On 2026-11-11 such sessions kept the heap full, so the JVM
     spent its CPU in GC and every new session start hung, while the liveness probe
     still answered true. Once a thread has died of an OutOfMemoryError (or a
     session start failed with one), `alive` answers false, and the Python side
     replaces the gateway (`_ensure_gateway` / the cleanup sweep). */

  @volatile private var fatal: Option[String] = None

  /** Why the gateway counts as dead ("" while it does not). */
  def fatal_error(): String = fatal.getOrElse("")

  def note_fatal(where: String, exn: Throwable): Unit =
    if (fatal.isEmpty && fatal_on_oom) {
      fatal = Some(s"$where: ${exn.getClass.getName}: ${exn.getMessage}")
      Output.error_message(s"Gateway marked dead: ${fatal.get}")
    }

  /** ISABELLE_GATEWAY_FATAL_ON_OOM=false keeps the old behaviour (diagnostics). */
  private val fatal_on_oom: Boolean =
    !sys.env.get("ISABELLE_GATEWAY_FATAL_ON_OOM").map(_.trim.nn.toLowerCase).exists(
      Set("0", "false", "no", "off"))

  /** Records a thread that died of an OutOfMemoryError; prints every uncaught
   *  exception as the JVM default handler does. */
  val uncaught_handler: Thread.UncaughtExceptionHandler =
    new Thread.UncaughtExceptionHandler { def uncaughtException(thread: Thread | Null, exn: Throwable | Null): Unit = {
      exn.nn match {
        case _: OutOfMemoryError => note_fatal(s"thread \"${thread.nn.getName}\" died", exn.nn)
        case _ =>
      }
      System.err.nn.print(s"Exception in thread \"${thread.nn.getName}\" ")
      exn.nn.printStackTrace(System.err)
    } }

  def get_repl_backend(show_states: Boolean): ReplBackend = new ReplBackend(show_states)
  def get_repl_backend_with_cache(show_states: Boolean, enable_cache: Boolean): ReplBackend = 
    new ReplBackend(show_states, enable_cache)
    
  def get_repl_backend_with_full_cache_config(show_states: Boolean, enable_cache: Boolean, max_cache_size: Int, field: String = "HOL"): ReplBackend = 
    new ReplBackend(show_states, enable_cache, max_cache_size, field = field)

  def get_repl_backend_with_memory_management(show_states: Boolean, enable_cache: Boolean, max_cache_size: Int, field: String = "HOL"): ReplBackend =
    new ReplBackend(show_states, enable_cache, max_cache_size, field = field)

  def get_repl_backend_with_initial_theories(show_states: Boolean, enable_cache: Boolean, max_cache_size: Int, initial_thys: java.util.List[String], field: String = "HOL", session_dirs: java.util.List[String] = java.util.List.of[String]().nn): ReplBackend =
    make_backend(None, show_states, enable_cache, max_cache_size, initial_thys, field, session_dirs)

  /* Tagged backends and the reaper.

     The Python server tags every backend with its session id. The tag is
     registered BEFORE the backend starts its prover, so a backend whose creation
     the Python side gave up on (timeout, error) can still be found and stopped
     (close_backend), and the periodic reaper (reap_backends) stops every tagged
     backend that the Python registry no longer knows. Stopping = shutdown of the
     backend's Session_Manager: every Isabelle session of it is stopped, which
     terminates its prover process group. */

  private val registry_lock = new Object
  private var registry_seq = 0L
  private val registry = scala.collection.mutable.Map.empty[String, (Long, Session_Manager)]

  private def make_backend(tag: Option[String], show_states: Boolean, enable_cache: Boolean,
      max_cache_size: Int, initial_thys: java.util.List[String], field: String,
      session_dirs: java.util.List[String]): ReplBackend = {
    val manager = new Session_Manager(show_states, enable_cache, max_cache_size)
    tag.foreach { t =>
      val previous = registry_lock.synchronized {
        registry_seq += 1
        registry.put(t, (registry_seq, manager))
      }
      previous.foreach { case (_, m) => stop_manager_async(m) }
    }
    try {
      new ReplBackend(show_states, enable_cache, max_cache_size, initial_thys.asScala.toList,
        Some(manager), field, session_dirs.asScala.toList)
    } catch {
      case exn: Throwable =>
        tag.foreach(t => registry_lock.synchronized {
          if (registry.get(t).exists(_._2 eq manager)) registry.remove(t)
        })
        // In the background: the caller gets the creation error at once (not a
        // shutdown error, and not after waiting for a shutdown already running
        // from close_backend or the reaper).
        stop_manager_async(manager)
        throw exn
    }
  }

  def get_repl_backend_tagged(tag: String, show_states: Boolean, enable_cache: Boolean, max_cache_size: Int, initial_thys: java.util.List[String], field: String, session_dirs: java.util.List[String]): ReplBackend =
    make_backend(Some(tag), show_states, enable_cache, max_cache_size, initial_thys, field, session_dirs)

  /* Groups: one prover per task group (ISABELLE_SHARED_PROVER_PER_GROUP, Python side).

     A grouped backend is tagged like any other, but its Session_Manager belongs to its
     group: every backend of the group gets the same shared-mode manager, hence the same
     Isabelle session (one poly process) per (field, dirs), and works on its own document
     nodes. A member leaves the group by exit(), close_backend or the reaper
     (release_member, idempotent): its nodes are cleared, the provers that no member uses
     any more are stopped (Session_Manager.stop_unused), and the group's last member stops
     the manager with all its provers. */

  private final class Group(val manager: Session_Manager) { var members: Set[String] = Set.empty }
  private val groups = scala.collection.mutable.Map.empty[String, Group]
  private val member_group = scala.collection.mutable.Map.empty[String, String]   // tag -> group
  private val member_backend = scala.collection.mutable.Map.empty[String, ReplBackend]

  def get_repl_backend_grouped(tag: String, group: String, show_states: Boolean, max_cache_size: Int, initial_thys: java.util.List[String], field: String, session_dirs: java.util.List[String]): ReplBackend = {
    val manager = registry_lock.synchronized {
      val g = groups.get(group).filter(!_.manager.is_closed).getOrElse {
        val g = new Group(new Session_Manager(show_states, false, max_cache_size, shared = true))
        groups(group) = g
        g
      }
      g.members += tag
      member_group(tag) = group
      registry_seq += 1
      registry.put(tag, (registry_seq, g.manager))
      g.manager
    }
    try {
      val backend = new ReplBackend(show_states, false, max_cache_size, initial_thys.asScala.toList,
        Some(manager), field, session_dirs.asScala.toList, group_tag = Some(tag))
      val still_member = registry_lock.synchronized {
        val member = member_group.contains(tag)
        if (member) member_backend(tag) = backend
        member
      }
      // released while it started (close_backend): give its nodes back at once
      if (!still_member) {
        try backend.release_shared_nodes()
        finally manager.stop_unused()
      }
      backend
    } catch {
      case exn: Throwable =>
        // in the background, like stop_manager_async above: the caller gets its error at once
        Isabelle_Thread.fork(name = "release_failed_member") {
          try { if (!release_member(tag)) manager.stop_unused() }
          catch { case e: Throwable => Output.error_message(s"Error releasing backend $tag: ${Exn.message(e)}") }
        }
        throw exn
    }
  }

  /** Remove `tag` from its group: clear its backend's nodes; stop the provers that no other
   *  member uses, or the group's manager when it was the last member. False when `tag` is no
   *  group member (any more). */
  def release_member(tag: String): Boolean = {
    val released = registry_lock.synchronized {
      member_group.remove(tag).map { group =>
        registry.remove(tag)
        val backend = member_backend.remove(tag)
        val stop: Option[() => Unit] = groups.get(group).map { g =>
          g.members -= tag
          if (g.members.isEmpty) { groups.remove(group); () => g.manager.shutdown() }
          else () => g.manager.stop_unused()
        }
        (backend, stop)
      }
    }
    released.foreach { case (backend, stop) =>
      try backend.foreach(_.release_shared_nodes())
      catch { case e: Throwable => Output.error_message(s"Error releasing backend $tag: ${Exn.message(e)}") }
      finally stop.foreach(_())
    }
    released.isDefined
  }

  private def is_member(tag: String): Boolean = registry_lock.synchronized(member_group.contains(tag))

  private def release_member_async(tag: String): Unit =
    Isabelle_Thread.fork(name = "release_member") {
      try release_member(tag)
      catch { case e: Throwable => Output.error_message(s"Error releasing backend $tag: ${Exn.message(e)}") }
    }

  /** Members per group (diagnostics, tests). */
  def group_members(): java.util.Map[String, java.util.List[String]] =
    registry_lock.synchronized(groups.map { case (g, grp) => g -> grp.members.toList.sorted.asJava }.toMap).asJava

  private def stop_manager_async(manager: Session_Manager): Unit =
    Isabelle_Thread.fork(name = "reap_backend") {
      try manager.shutdown()
      catch {
        case e: Throwable => Output.error_message(s"Error reaping backend: ${Exn.message(e)}")
      }
    }

  /** Stop the backend tagged `tag` (also one still starting) in the background.
   *  False when no such backend is registered. */
  def close_backend(tag: String): Boolean =
    if (is_member(tag)) { release_member_async(tag); true }
    else registry_lock.synchronized(registry.remove(tag)) match {
      case Some((_, manager)) => stop_manager_async(manager); true
      case None => false
    }

  /** The registration counter now: every backend registered so far has a number <= it. */
  def reap_fence(): Long = registry_lock.synchronized(registry_seq)

  /** Stop, in the background, every tagged backend registered at or before `fence`
   *  whose tag is not in `live`; forget backends that are already shut down.
   *  Returns the tags it stops. The caller takes `fence` BEFORE it reads its live
   *  set, so a backend registered after that read is never reaped by this call. */
  def reap_backends(live: java.util.List[String], fence: Long): java.util.List[String] = {
    val keep = live.asScala.toSet
    val reaped = registry_lock.synchronized {
      registry.filterInPlace { case (_, (_, m)) => !m.is_closed }
      val victims = registry.toList.collect {
        case (t, (seq, m)) if seq <= fence && !keep.contains(t) => (t, m)
      }
      victims.foreach { case (t, _) => registry.remove(t) }
      victims
    }
    reaped.foreach { case (t, m) => if (is_member(t)) release_member_async(t) else stop_manager_async(m) }
    reaped.map(_._1).asJava
  }

  /** Tags of the registered backends that are not shut down (diagnostics, tests). */
  def registered_backends(): java.util.List[String] =
    registry_lock.synchronized(registry.collect { case (t, (_, m)) if !m.is_closed => t }.toList).asJava

  private var shared_session_manager: Option[Session_Manager] = None

  def get_shared_session_manager(show_states: Boolean, enable_cache: Boolean, max_cache_size: Int): Session_Manager = {
    if (shared_session_manager.isEmpty) {
      shared_session_manager = Some(new Session_Manager(show_states, enable_cache, max_cache_size))
    }
    shared_session_manager.get
  }

  def get_repl_backend_with_shared_cache(show_states: Boolean, enable_cache: Boolean, max_cache_size: Int, initial_thys: java.util.List[String], field: String = "HOL"): ReplBackend = {
    val session_manager = get_shared_session_manager(show_states, enable_cache, max_cache_size)
    new ReplBackend(show_states, enable_cache, max_cache_size, initial_thys.asScala.toList, Some(session_manager), field)
  }
  
  def clear_shared_session_manager(): Unit = {
    shared_session_manager.foreach(_.shutdown())
    shared_session_manager = None
  }
}

object Gateway_App {
  def main(args: Array[String]): Unit = {
    Thread.setDefaultUncaughtExceptionHandler(ReplBackendGateway.uncaught_handler)
    val gateway = new GatewayServer(ReplBackendGateway, 0)
    gateway.start()
    val port = gateway.getListeningPort
    Output.writeln(port.toString, stdout = true)
  }
}
