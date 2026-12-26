package repl

import scala.language.unsafeNulls

import isabelle._

/** MULTI-FILE sessions: a file and every theory it imports from source are nodes of ONE
 *  PIDE document whose text is the text on disk (Headless.Resources.load_theories, which
 *  diffs each file against the version loaded before). Isabelle itself decides what an
 *  edit of any of them re-checks; nothing is reopened, and nothing is skipped.
 *
 *  Several backends of a shared prover may each sync a file: a theory that two of them
 *  need is one node, required by both (`id`), and purged when nobody needs it.
 *
 *  Unlike the wrapper model (Edit_Utils.get_thy_header_edits) the file is checked with
 *  its own header, so it sees exactly what it imports, as in `isabelle build`. */
final class File_Sync(session: Headless.Session) {
  private val id: UUID.T = UUID.random()
  private var file: Option[Document.Node.Name] = None
  private var theories: List[Document.Node.Name] = Nil  // topological order, `file` last
  private var unused: List[Document.Node.Name] = Nil  // given up, not emptied yet

  private def resources: Headless.Resources = session.resources

  /** The file being shown, and the theories it is made of (itself included). */
  def nodes: List[Document.Node.Name] = theories
  def shown: Option[Document.Node.Name] = file

  /** The node of a theory file, named as an import of it from another file names it: under
   *  its session when the session directories know the file, Draft otherwise. A file whose
   *  theory is already in the image is opened as Draft too: the image cannot be edited. */
  private def file_node(path: Path): Document.Node.Name =
    resources.find_theory(path.file).filterNot(resources.loaded_theory(_)).getOrElse(
      resources.import_name(Sessions.DRAFT, path.dir.implode,
        Thy_Header.theory_name(path.file_name)))

  /** Bring the document in line with the disk; ERROR when a header or an import is bad. */
  def update(path: Path): Document.Node.Name = {
    val node = file_node(path)
    val deps = resources.dependencies(session.conditions, List(node -> Position.none)).check_errors
    File_Sync.check_acyclic(deps.entries)
    val names = deps.theories
    resources.load_theories(session, id, names, deps.loaded_files,
      unicode_symbols = false, progress = new Progress)
    val known = theories.toSet
    Stable_Snapshot.set_loading(session, names.filterNot(n => n == node || known(n)).map(_.theory))
    val current = names.toSet
    val dropped = theories.filterNot(current)
    theories = names
    file = Some(node)
    drop(dropped)
    node
  }

  /** Give up theories; the ones nobody needs any more are emptied, which frees their memory. */
  private def drop(names: List[Document.Node.Name]): Unit =
    if (names.nonEmpty || unused.nonEmpty) {
      if (names.nonEmpty) resources.unload_theories(session, id, names)
      unused = (unused ::: names).distinct
      Stable_Snapshot.await(session)  // may fail: before anything is purged, `unused` keeps them
      val (purged, _) = resources.purge_theories(Some(unused))
      unused = Nil
      Stable_Snapshot.unlimited {
        session.update(Document.Blobs.empty, purged.flatMap(File_Sync.clear_edits(session, _)))
      }
    }

  def release(): Unit = {
    val names = theories
    theories = Nil
    file = None
    if (session.is_ready) drop(names)
  }

  /** Report on the file as Document_Utils.node_status_report, for the file AND its imports:
   *  waits (at most `budget_ms`) for all of them; `success` needs all of them to be free of
   *  errors; `imports` lists each imported file that is not clean (failed, not finished, or
   *  with an executed `sorry`), `imports_total` counts the imported files. */
  def report(budget_ms: Long): Chunk_Report = {
    val node = file.getOrElse(error("no file loaded"))
    val start = System.currentTimeMillis()
    val deadline = start + budget_ms

    def settled(): Boolean = {
      val version = Stable_Snapshot.await(session).version
      val state = session.get_state()
      theories.forall(name =>
        File_Sync.settled(state, version, version.nodes(name).commands.iterator))
    }
    File_Sync.await(session, deadline)(settled())

    val own = Document_Utils.node_status_report(session, node, 1, 0L, absolute_lines = true)
    val version = Stable_Snapshot.await(session).version
    val state = session.get_state()
    val imports = theories.filterNot(_ == node)
    val entries = imports.map(import_entry(state, version, _))
    val timed_out = own.timed_out || entries.exists(_.unfinished)
    val success = own.success && !timed_out && entries.forall(_.status == "ok")
    Chunk_Report(success,
      own.fields ++ JSON.Object(
        "timed_out" -> timed_out,
        "success" -> success,
        "elapsed_ms" -> (System.currentTimeMillis() - start).toInt,
        "imports_total" -> imports.length,
        "imports" -> entries.filterNot(_.clean).map(_.json)),
      timed_out)
  }

  private case class Entry(status: String, clean: Boolean, json: JSON.T) {
    def unfinished: Boolean = status == "running" || status == "unprocessed"
  }

  private def import_entry(
    state: Document.State, version: Document.Version, name: Document.Node.Name
  ): Entry = {
    val node = version.nodes(name)
    val commands =
      node.commands.toList.filterNot(_.is_ignored)
        .map(command => (command, File_Sync.status(state, version, command)))
    def line(command: Command): Int = node.command_start_line(command).getOrElse(1)
    def having(status: String): List[Command] = commands.collect { case (c, s) if s == status => c }

    val failed = having("failed")
    val running = having("running")
    val sorry = commands.collect {
      case (c, "ok") if Proof_Facts.is_unproved(c) => line(c) }
    val status =
      if (failed.nonEmpty) "failed"
      else if (running.nonEmpty) "running"
      else if (commands.exists(_._2 == "unprocessed")) "unprocessed"
      else "ok"
    val errors = failed.take(File_Sync.MAX_ERRORS).map { c =>
      val text =
        state.command_results(version, c).iterator.collect {
          case (_, XML.Elem(Markup(Markup.ERROR_MESSAGE, _), body)) => Pretty.string_of(body)
        }.filter(_.nonEmpty).mkString("\n")
      JSON.Object("line" -> line(c), "kind" -> c.span.name, "id" -> c.id, "text" -> text): JSON.T
    }
    Entry(status, status == "ok" && sorry.isEmpty,
      JSON.Object(
        "file" -> name.node,
        "status" -> status,
        "errors_total" -> failed.length,
        "errors" -> errors,
        "running" -> running.take(File_Sync.MAX_ERRORS).map(c =>
          (JSON.Object("line" -> line(c), "kind" -> c.span.name) ++
            Running_Clock.json(session, state, version, c)): JSON.T),
        "commands_left" ->
          commands.takeWhile(p => !File_Sync.is_cancelled(state, version, p._1))
            .count(p => p._2 == "running" || p._2 == "unprocessed"),
        "sorry_lines" -> sorry))
  }

  /** Whether the current file's final `end` was executed: other theories can then import it. */
  private def ended(node: Document.Node.Name): Boolean = {
    val version = Stable_Snapshot.await(session).version
    val state = session.get_state()
    version.nodes(node).commands.reverse.iterator.find(!_.is_ignored).exists(command =>
      command.span.name == "end" && File_Sync.status(state, version, command) == "ok")
  }

  /** Run a read-only command after the file's `end`, in a theory of its own that imports the
   *  file. The file is not edited: an insertion, even a temporary one, would check every
   *  theory that imports it again. None when the file is not complete (the caller then
   *  inserts the command: no theory can depend on an incomplete one). */
  def query(text: String, budget_ms: Long): Option[Boolean] =
    file.filter(ended).map { node =>
      val base = "IPS_Query_" + id.toString.replace("-", "").nn.take(12)
      val name = Document.Node.Name(node.master_dir + "/" + base + ".thy", theory = base)
      val head = "theory " + base + "\n  imports " + quote(node.theory_base_name) + "\nbegin\n"
      val source = head + text + "\nend\n"
      val thy =
        Resources.Thy(name = name, pos = Position.none, imports = List(node -> Position.none),
          options = Nil, keywords = Nil, abbrevs = Nil).eval_conditions(session.conditions)
      try {
        session.update(Document.Blobs.empty, List(
          name -> Document.Node.Thy[Text.Edit, Text.Perspective](thy),
          name -> Edit_Utils.edit_from_text_edit(Text.Edit.insert(0, source)),
          name -> Edit_Utils.set_required_edit(true)))
        Document_Utils.output_command_at_offset(session, name, head.length, budget_ms)
      }
      finally session.update(Document.Blobs.empty, File_Sync.clear_edits(name, source))
    }
}

object File_Sync {
  /** Errors (and running commands) listed per imported file. */
  val MAX_ERRORS = 5

  /** ok | failed | running | unprocessed, as in Document_Utils.node_status_report. */
  def status(state: Document.State, version: Document.Version, command: Command): String =
    scala.util.Try(state.command_status(version, command)).toOption match {
      case Some(s) if s.is_failed || s.is_canceled => "failed"
      case Some(s) if s.maybe_consolidated => "ok"
      case Some(s) if s.is_running => "running"
      case Some(_) => "unprocessed"
      case None => "ok"  // PIDE advanced past this version
    }

  /** Nothing left to wait for: every command is done, or it follows a cancelled one (PIDE
   *  does not run what follows a command that was interrupted) and none is running. */
  def settled(
    state: Document.State, version: Document.Version, commands: Iterator[Command]
  ): Boolean = {
    var cancelled = false
    commands.forall { command =>
      val result = status(state, version, command) match {
        case "running" => false
        case "unprocessed" => cancelled
        case _ => true
      }
      cancelled ||= is_cancelled(state, version, command)
      result
    }
  }

  def is_cancelled(state: Document.State, version: Document.Version, command: Command): Boolean =
    scala.util.Try(state.command_status(version, command)).toOption.exists(_.is_canceled)

  /** Poll until the condition holds twice in a row (between two commands none is running for a
   *  moment) or the deadline passes; whether it held. */
  def await(session: Session, deadline: Long)(settled: => Boolean): Boolean = {
    var held = if (settled) 1 else 0
    if (held == 1) { session.output_delay.sleep(); if (settled) held = 2 else held = 0 }
    while (held < 2 && System.currentTimeMillis() < deadline) {
      session.output_delay.sleep()
      held = if (settled) held + 1 else 0
    }
    held >= 2
  }

  /** ERROR for theories that import themselves, directly or over others. Isabelle's `dependencies`
   *  lets them pass, and the prover then never runs their commands: nothing to wait for. */
  def check_acyclic(theories: List[Resources.Thy]): Unit = {
    val imports = theories.map(thy => thy.name -> thy.imports.map(_._1)).toMap
    var done = Set.empty[Document.Node.Name]
    def visit(name: Document.Node.Name, importers: List[Document.Node.Name]): Unit =
      if (importers.contains(name)) {
        val cycle = name :: (name :: importers.takeWhile(_ != name)).reverse
        error("Cyclic imports: " + cycle.map(n => quote(n.node)).mkString(" imports "))
      }
      else if (!done(name)) {
        imports.getOrElse(name, Nil).foreach(visit(_, name :: importers))
        done += name
      }
    theories.foreach(thy => visit(thy.name, Nil))
  }

  /** Empty a node and stop requiring it. */
  def clear_edits(session: Headless.Session, name: Document.Node.Name): List[Document.Edit_Text] =
    clear_edits(name, Document_Utils.node_source(session, name))

  def clear_edits(name: Document.Node.Name, text: String): List[Document.Edit_Text] = {
    val remove: List[Document.Edit_Text] =
      if (text.isEmpty) Nil
      else List(name -> Edit_Utils.edit_from_text_edits(Text.Edit.removes(0, text)))
    remove ::: List(name -> Edit_Utils.set_required_edit(false))
  }
}
