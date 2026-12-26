package repl

import isabelle._

/** Which imported files a prover has checked from source, for the server's count of checks that
 *  repeat an earlier one (server/app/services/source_checks.py). An evaluation of a file is known
 *  by the prover and the execution of its last command: an edit of the file, or of a file it
 *  imports, gives a new execution, and several sessions that show the file on one prover see the
 *  same one. */
object Source_Checks {
  private val reported = new java.util.WeakHashMap[Session, Set[(String, Document_ID.Exec)]]

  /** The files that `file` imports from source, directly or indirectly, imported ones first, when
   *  all of them are settled and at least one evaluation was not reported before (`"new"`):
   *  `{"files": [{file, theory, new, clean, digest, imports, busy}], "imports": [...]}`.
   *  `digest` covers the text of the file and of all files it imports from source; `busy` are the
   *  times (ms) in which commands of the file ran; `imports` are files of the list (the last one:
   *  of `file` itself). Else "". Does not wait for the prover. */
  def report(session: Headless.Session, file: Document.Node.Name, wrapper: String): String = {
    val snapshot = session.snapshot()
    if (snapshot.is_outdated) return ""
    val version = snapshot.version
    val state = session.get_state()
    val assignment =
      scala.util.Try(state.the_assignment(version)).toOption match {
        case Some(a) => a
        case None => return ""
      }
    def commands(name: Document.Node.Name): List[Command] =
      version.nodes(name).commands.toList.filterNot(_.is_ignored)
    def exec(command: Command): Option[Document_ID.Exec] =
      assignment.get(command.id).headOption  // the evaluation; print functions follow

    var order = List.empty[Document.Node.Name]  // reversed
    var visited = Set(file)
    // the files imported by `name`; those of the wrapper theory count as imported by its importer
    def imports(name: Document.Node.Name): List[Document.Node.Name] =
      version.nodes(name).thy.imports.map(_._1).flatMap(imp =>
        if (imp == file) Nil
        else if (imp.theory_base_name == wrapper) imports(imp)
        else if (version.nodes(imp).commands.isEmpty) Nil  // in the image
        else List(imp)).distinct
    def visit(name: Document.Node.Name): Unit =
      if (!visited(name)) {
        visited += name
        imports(name).foreach(visit)
        order ::= name
      }
    imports(file).foreach(visit)
    val names = order.reverse

    val evals =
      for { name <- names; id <- commands(name).lastOption.flatMap(exec) } yield (name.node, id)
    val known = reported.synchronized { Option(reported.get(session)).map(_.nn).getOrElse(Set.empty) }
    if (evals.length < names.length || evals.forall(known)) return ""
    val status =
      names.map(name => name -> commands(name).map(c => c -> File_Sync.status(state, version, c))).toMap
    if (!names.forall(name =>
        File_Sync.settled(state, version, commands(name).iterator))) return ""
    reported.synchronized {
      // what is not in the document any more cannot be reported again: executions are never reused
      val now = Option(reported.get(session)).map(_.nn).getOrElse(Set.empty)
      reported.put(session, now.filter { case (_, id) => state.execs.contains(id) } ++ evals)
    }

    val fresh = evals.toSet -- known
    var digests = Map.empty[Document.Node.Name, String]
    val files =
      for ((name, eval) <- names zip evals) yield {
        val direct = imports(name)
        val source = version.nodes(name).source
        digests += name -> SHA1.digest(source + direct.flatMap(digests.get).mkString("\n", "\n", "")).toString
        val checked = status(name)
        val clean = checked.forall { case (c, s) =>
          s == "ok" && c.span.name != "sorry" && c.span.name != "oops" }
        JSON.Object(
          "file" -> name.node,
          "theory" -> name.theory,
          "new" -> fresh(eval),
          "clean" -> clean,
          "digest" -> digests(name),
          "imports" -> direct.map(_.node),
          "busy" -> Running_Clock.busy(session, checked.flatMap(p => exec(p._1)))
            .map { case (s, e) => List(s, e) })
      }
    JSON.Format(JSON.Object("files" -> files, "imports" -> imports(file).map(_.node)))
  }
}
