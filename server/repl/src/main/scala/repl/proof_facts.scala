package repl

import isabelle._

/** What decides, besides the status of its commands, whether a checked file is proved: whether it
 *  has its `end`, commands and header options that leave a proof out, files that changed on disk
 *  after they were read, and theorems of its imports and of the heap that were made without a proof
 *  (Unproved.ML). Collected from ONE version of the document after a check, for the server's
 *  verdict (server/app/services/verdict.py), which is the only place that judges them. */
object Proof_Facts {
  /** The commands that end a proof without proving anything (`\<proof>` is Isar's other `sorry`). */
  private val unproved_commands = Set("sorry", "\\<proof>", "oops")

  def is_unproved(command: Command): Boolean =
    !command.is_ignored && unproved_commands(command.span.name)

  /** The files that `file` imports from source, directly or indirectly, imported ones first;
   *  `wrapper` is the theory that the server puts between a file and its imports. */
  def imported(
    version: Document.Version, file: Document.Node.Name, wrapper: String
  ): List[Document.Node.Name] = {
    var order = List.empty[Document.Node.Name]  // reversed
    var visited = Set(file)
    def visit(name: Document.Node.Name): Unit =
      if (!visited(name)) {
        visited += name
        imports(version, name, file, wrapper).foreach(visit)
        order ::= name
      }
    imports(version, file, file, wrapper).foreach(visit)
    order.reverse
  }

  /** The files imported by `name`; those of the wrapper theory count as imported by its importer. */
  def imports(
    version: Document.Version, name: Document.Node.Name, file: Document.Node.Name, wrapper: String
  ): List[Document.Node.Name] =
    version.nodes(name).thy.imports.map(_._1).flatMap(imp =>
      if (imp == file) Nil
      else if (imp.theory_base_name == wrapper) imports(version, imp, file, wrapper)
      else if (version.nodes(imp).commands.isEmpty) Nil  // in the image
      else List(imp)).distinct

  /** Why Isabelle leaves out proofs of this theory, or all of it: options in its header. */
  private def left_out(thy: Resources.Thy): Option[String] = {
    val options =
      thy.options.filter(spec =>
        (spec.name == "skip_proofs" || spec.name == "quick_and_dirty") && !spec.value.contains("false"))
    val ((proofs, bad), _) = thy.condition_bad_errors
    if (options.nonEmpty) Some("its header has the option " + options.map(_.toString).mkString(", "))
    else if (bad.isEmpty) None
    else Some((if (proofs) "its proofs were skipped " else "it was skipped ") + bad)
  }

  private def on_disk[A](read: => A): Option[A] = scala.util.Try(read).toOption

  /** The files whose text on disk is not the text in the document, those loaded by commands
   *  (`ML_file` etc.) included. */
  private def changed(node: Document.Node, name: Document.Node.Name, text: Boolean): List[String] = {
    val own =
      if (text && !on_disk(Symbol.output(false, File.read(name.path))).contains(node.source)) List(name.node)
      else Nil
    val loaded =
      for {
        command <- node.load_commands
        (blob, digest) <- command.blobs_defined
        if !on_disk(Bytes.read(blob.path).sha1_digest).contains(digest)
      } yield blob.node
    own ::: loaded
  }

  /** The facts as JSON; `synced`: the document has the file's text as it is on disk (File_Sync).
   *  `header`: false when the file's header was refused, because an import cannot be loaded or has
   *  errors: the text then stands below an older header, or none;
   *  `loaded`: files that a command read by itself (a text sent by the client has no digests of
   *  them); `not_ok`: commands that are not finished without error; `unproved`: null when a command is
   *  not ok, or when the search did not end within the budget (it goes on from there next time). */
  def report(
    session: Headless.Session, file: Document.Node.Name, wrapper: String, synced: Boolean,
    unproved: => Option[List[String]]
  ): JSON.Object.T = {
    val version = Stable_Snapshot.await(session).version
    val state = session.get_state()
    val names = imported(version, file, wrapper) ::: List(file)

    def at(name: Document.Node.Name, command: Command): JSON.Object.T =
      JSON.Object("file" -> name.node, "kind" -> command.span.name,
        "line" -> version.nodes(name).command_start_line(command).getOrElse(1))
    val commands =
      for (name <- names; command <- version.nodes(name).commands.toList if !command.is_ignored)
        yield (name, command, File_Sync.status(state, version, command))
    val not_ok = commands.filter(_._3 != "ok")
    val without_proof =
      commands.collect { case (name, command, _) if is_unproved(command) => at(name, command) }
    val found =  // the slow part, only when everything else is in order
      if (commands.isEmpty || not_ok.nonEmpty || without_proof.nonEmpty) None else unproved

    JSON.Object(
      "commands" -> commands.length,
      "header" -> (synced ||
        version.nodes(file).thy.imports.exists(_._1.theory_base_name == wrapper)),
      "not_ok" -> not_ok.take(File_Sync.MAX_ERRORS).map { case (name, command, status) =>
        at(name, command) + ("status" -> status) },
      "ended" -> commands.lastOption.exists { case (name, command, _) =>
        name == file && command.span.name == "end" },
      "without_proof" -> without_proof,
      "left_out" -> names.flatMap(name =>
        left_out(version.nodes(name).thy).map(why => JSON.Object("file" -> name.node, "why" -> why))),
      "changed" -> names.flatMap(name =>
        changed(version.nodes(name), name, synced || name != file)).distinct,
      "loaded" -> names.flatMap(name =>
        version.nodes(name).load_commands.flatMap(_.blobs_undefined).map(_.node)).distinct,
      "unproved" -> found.map { case head :: names =>
          JSON.Object("total" -> head.stripPrefix("count=").toInt, "theorems" -> names)
        case Nil => JSON.Object("total" -> 0, "theorems" -> Nil) }.orNull)
  }
}
