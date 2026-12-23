package repl

import scala.language.unsafeNulls

import isabelle._

/** Low-level Isabelle server lifecycle: start/stop the `isabelle server`
 *  process and start/stop individual headless sessions on it (via
 *  Server_Commands, with reflective access to Server.Context). `start_session`'s
 *  `dirs` adds session ROOT directories (like `isabelle build -d`) so a session
 *  can start on a USER HEAP (heap-pool model — Stage 3). Shared infrastructure
 *  used only by [[Session_Manager]]; neither MCP workflow touches it directly. */
object Server_Utils {
  private def withServerContext(
      server_info: Server.Info,
      server: Server
  )(f: Server.Context => JSON.Object.T): JSON.Object.T =
    using(server_info.connection()) { connection =>

      val ctxClass = Class.forName("isabelle.Server$Context")
      val ctor = ctxClass.nn.getDeclaredConstructors.head
      ctor.setAccessible(true)
      val ctx =
        ctor.newInstance(server, connection).asInstanceOf[Server.Context]
      f(ctx)
    }

  /** Server.init registers the server in the user's servers.db (SQLite). Session backends are
   *  created concurrently (ISABELLE_PARALLEL_SESSION_CREATE), and concurrent registrations
   *  fail with SQLITE_BUSY: serialize them in this JVM. Another process using the same
   *  database (a second pool server) can still collide, so a failed attempt is retried. */
  private val init_lock = new Object

  def start_server(): (Server.Info, Server) = {
    def attempt_start_server(): Option[(Server.Info, Server)] = {
      val server_name = UUID.random_string()
      // Isabelle 2026: Server.init takes a mandatory Logger as its first arg.
      try {
        val (server_info, server_opt) =
          init_lock.synchronized { Server.init(new Console_Logger(), name = server_name) }
        server_opt.map(server => (server_info, server))
      } catch {
        case exn: java.sql.SQLException =>
          Output.warning(s"Server.init failed (${exn.getMessage}); retrying")
          Time.seconds(0.5).sleep()
          None
      }
    }

    def retry_attempt_start_server(max_retries: Int): Option[(Server.Info, Server)] =
      LazyList.continually(attempt_start_server()).take(max_retries).find(_.isDefined).flatten

    val max_retries = sys.env.get("ISABELLE_SERVER_START_RETRIES").flatMap(_.toIntOption).getOrElse(5)
    retry_attempt_start_server(max_retries) match {

      case None => error(s"Unable to start server after ${max_retries} attempts.")
      case Some((server_info, server)) =>
        Output.writeln(s"Started server ${server_info.name}.")
        (server_info, server)
    }
  }

  def stop_server(server_info: Server.Info): Unit =
    Server.exit(server_info.name) match {
      case true  => Output.writeln(s"Stopped server ${server_info.name}.")
      case false => error(s"Failed to stop server ${server_info.name}.")
    }

  /** Session start does NOT build a session image that is missing or not up to date: it fails
   *  and names the image (start_on_current_image). A build inside the request can take minutes,
   *  bypasses the server's build gates, and runs beside a user's own `isabelle build` on the
   *  same HOME, where both write the same heap and log database (SQLITE_READONLY_DBMOVED,
   *  primary-key conflicts, a damaged build record). ISABELLE_SESSION_START_BUILD=true
   *  restores the old behaviour (Session_Start runs Build.build). */
  private val session_start_build: Boolean =
    sys.env.get("ISABELLE_SESSION_START_BUILD").map(_.trim.toLowerCase).exists(
      Set("1", "true", "yes", "on"))

  /** Start a session on an image that is up to date, and fail when it is not: the check
   *  Build.build_logic makes (no_build = true), with the options and dirs Session_Start would
   *  use. What the check read of the sources (`results.deps`) is what the session needs, too;
   *  Session_Start.command after the check would read all of them twice more (its own
   *  Sessions.background and Build.build), about 20 s on a large library. */
  private def start_on_current_image(
      server: Server,
      session: String,
      options: List[String],
      dirs: List[String],
      progress: Progress
  ): (JSON.Object.T, (UUID.T, Headless.Session)) = {
    val opts = Options.init(prefs = Server_Commands.default_preferences,
      update = options.map(Options.Spec.make))
    val session_dirs = dirs.map(Path.explode)
    val results = Build.build(opts, selection = Sessions.Selection.session(session),
      build_heap = true, no_build = true, dirs = session_dirs)
    if (!results.ok) {
      error(s"Session image $session is missing or not up to date, and " +
        "ISABELLE_SESSION_START_BUILD=false forbids building it during session start. " +
        s"Build it beforehand (isabelle build -b $session), or find out why it is outdated " +
        s"(isabelle build -n -v -o build_debug $session lists the differing sources).")
    }
    val background =
      Sessions.Background(results.deps(session),
        sessions_structure = Sessions.load_structure(opts, dirs = session_dirs),
        errors = results.deps.errors).check_errors
    val headless =
      Headless.Resources(opts, background, server.log).start_session(progress = progress)
    val id = UUID.random()
    (JSON.Object("session_id" -> id.toString, "tmp_dir" -> headless.tmp_dir_name), id -> headless)
  }

  def start_session(server_info: Server.Info, server: Server, options: List[String], field: String = "HOL", dirs: List[String] = Nil): UUID.T = {

     val session_start_json = withServerContext(server_info, server) { context =>

    val result_cell = Synchronized[Option[JSON.Object.T]](None)
    val error_cell  = Synchronized[Option[Throwable]](None)

    Isabelle_Thread.fork(name = "session_start") {
      try {
        val (res, entry) =
          if (!session_start_build)
            start_on_current_image(context.server, field, options, dirs, context.progress())
          else
            Server_Commands.Session_Start.command(
              Server_Commands.Session_Start.Args(
                build = Server_Commands.Session_Build.Args(session = field, options = options, dirs = dirs)),
              progress = context.progress(), log = context.server.log)
        context.server.add_session(entry)
        result_cell.change(_ => Some(res))
      } catch {
        case t: Throwable =>
          t match {
            case _: OutOfMemoryError => ReplBackendGateway.note_fatal("session start", t)
            case _ =>
          }
          error_cell.change(_ => Some(t))
          Output.error_message(s"Session_Start failed for session='$field' options=${options.mkString(",")}: ${Exn.message(t)}")
      }
    }.join()

    error_cell.value match {
      case Some(t) => error(s"Session start failed for session='$field': ${Exn.message(t)}")
      case None    => result_cell.value.getOrElse(error("Session start failed (no result and no captured error)"))
    }
  }

  val session_id = JSON.uuid(session_start_json, "session_id")
    .getOrElse(error("Unable to retrieve session id."))
  Output.writeln(s"Started session ${session_id}.")
  session_id
  }

  /** The session's stop failed and the forced teardown left something behind. The
   *  session is unregistered already: a retry cannot reach it, the caller must
   *  report it as not stopped. */
  final class Teardown_Incomplete(msg: String) extends RuntimeException(msg)

  def stop_session(
      server_info: Server.Info,
      server: Server,
      session_id: UUID.T
  ): Unit = {
    // Stop first, unregister after: a session whose stop fails stays registered,
    // so a retry (or the server's own shutdown) can still reach it.
    val session =
      try server.the_session(session_id)
      catch { case ERROR(_) => Output.writeln(s"Session ${session_id} already stopped."); return }
    val (session_stop_json, _) =
      try Server_Commands.Session_Stop.command(session)
      catch {
        case exn: Throwable if session.phase.isInstanceOf[isabelle.Session.Terminated] =>
          // stop() completed; Session_Stop only reports a nonzero prover return
          // code (e.g. a killed prover) as Server.Error. The prover exited before
          // the Stop, so the timer delays are still armed and hold the session.
          for (problem <- Session_Teardown.cancel_delays(session))
            Output.warning(s"Session ${session_id}: $problem")
          try server.remove_session(session_id)
          catch { case ERROR(_) => }
          Output.writeln(s"Stopped session ${session_id}: ${Exn.message(exn)}")
          return
        case exn: Throwable =>
          // Session.stop() gave up half way (its manager thread is dead, e.g. after
          // an OutOfMemoryError). A retry cannot help: stop() now waits for ever on
          // the Shutdown phase. Finish the teardown ourselves and unregister the
          // session, so neither its threads nor this server keep its state alive.
          val problems = Session_Teardown.force(session)
          try server.remove_session(session_id)
          catch { case ERROR(_) => }
          if (problems.isEmpty) {
            Output.error_message(s"Session ${session_id}: stop failed (${Exn.message(exn)}); " +
              "forced teardown done")
            return
          }
          else throw new Teardown_Incomplete(s"Session ${session_id}: stop failed " +
            s"(${Exn.message(exn)}); forced teardown incomplete: " + problems.mkString("; "))
      }
    try server.remove_session(session_id)
    catch { case ERROR(_) => }  // a concurrent stop of the same session removed it

    val return_code = session_stop_json.getOrElse(
      "return_code",
      error("Unable to retrieve session stop return code.")
    )
    Output.writeln(s"Stopped session ${session_id} with return code $return_code.")
  }
}
