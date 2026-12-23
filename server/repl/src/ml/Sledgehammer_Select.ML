(* Sledgehammer_Select.ML — sledgehammer on top of very large libraries.

   Isabelle's sledgehammer collects and ranks EVERY background theorem before it starts a prover.
   On libraries with hundreds of thousands of generated theorems (an instruction set as datatypes:
   n constructors give n * (n - 1) inequalities, in several collections) this takes minutes, so
   every call times out. ISABELLE_SLEDGEHAMMER_EXCLUDE names the sessions and theories whose
   global theorems are not collected: comma-separated session names ("X86-Instr") or theory names
   ("X86-Sem.X86_Iclass"), "*" at the end matches any rest. Unset or empty: Isabelle's own
   sledgehammer, unchanged.

   Isabelle has no option for this, so the first call in a prover process compiles two of
   Isabelle's own files (sledgehammer_fact.ML, sledgehammer.ML of the running version) under other
   names, with one condition added where a theorem is collected. If the text to patch is not found
   (another Isabelle version) the call fails with an error that says so. Theorems of the theories
   being edited, local facts and facts named in the goal's context are always collected. *)

structure Sledgehammer_Select =
struct

val patterns =
  getenv "ISABELLE_SLEDGEHAMMER_EXCLUDE"
  |> space_explode "," |> map Symbol.trim_blanks |> filter_out (fn s => s = "");

val active = not (null patterns);

fun matches pat name =
  (case try (unsuffix "*") pat of
    SOME prefix => String.isPrefix prefix name
  | NONE => pat = name);

fun excluded_theory name =
  let val session = Long_Name.qualifier name
  in exists (fn pat => matches pat session orelse matches pat name) patterns end;

val theories = Synchronized.var "Sledgehammer_Select.theories" (Symtab.empty: bool Symtab.table);

fun excluded facts name =
  (case try (Name_Space.the_entry (Facts.space_of facts)) name of
    NONE => false
  | SOME {theory_long_name, ...} =>
      (case Symtab.lookup (Synchronized.value theories) theory_long_name of
        SOME b => b
      | NONE =>
          let val b = excluded_theory theory_long_name
          in Synchronized.change theories (Symtab.update (theory_long_name, b)); b end));

type run =
  Sledgehammer_Prover.params -> Sledgehammer_Prover.mode -> (string -> unit) option -> int ->
    Sledgehammer_Fact.fact_override -> Proof.state -> bool * (Sledgehammer.sledgehammer_outcome * string);

val compiled = Unsynchronized.ref (NONE: run option);

fun put (f: run) = compiled := SOME f;

end;

structure Sledgehammer_Select =
struct

open Sledgehammer_Select;

local

val context = Context.the_generic_context ();

fun replace_text name (a, b) text =
  let
    val n = size a;
    val (pre, post) = Substring.position a (Substring.full text);
  in
    if Substring.isEmpty post then
      error ("ISABELLE_SLEDGEHAMMER_EXCLUDE is not supported with this Isabelle version: " ^
        quote a ^ " not found in " ^ name)
    else Substring.concat [pre, Substring.full b, Substring.triml n post]
  end;

fun compile name patches =
  let val path = Path.explode ("~~/src/HOL/Tools/Sledgehammer/" ^ name) in
    ML_Context.eval ML_Compiler.flags Position.none
      (ML_Lex.read_source_text (fold (replace_text name) patches (File.read path), Position.none))
  end;

fun compile_all () =
 (compile "sledgehammer_fact.ML"
   [("signature SLEDGEHAMMER_FACT =", "signature SLEDGEHAMMER_SELECT_FACT ="),
    ("structure Sledgehammer_Fact : SLEDGEHAMMER_FACT",
     "structure Sledgehammer_Select_Fact : SLEDGEHAMMER_SELECT_FACT"),
    ("        if name0 <> \"\" andalso\n",
     "        if name0 <> \"\" andalso global andalso Sledgehammer_Select.excluded global_facts name0 " ^
     "then accum else\n        if name0 <> \"\" andalso\n")];
  compile "sledgehammer.ML"
   [("signature SLEDGEHAMMER =", "signature SLEDGEHAMMER_SELECT_RUN ="),
    ("structure Sledgehammer : SLEDGEHAMMER", "structure Sledgehammer_Select_Run : SLEDGEHAMMER_SELECT_RUN"),
    ("(nearly_all_facts_of_context ctxt", "(Sledgehammer_Select_Fact.nearly_all_facts_of_context ctxt")];
  ML_Context.eval ML_Compiler.flags Position.none
    (ML_Lex.read_source_text ("val _ = Sledgehammer_Select.put (fn params => fn mode => fn output => fn i => " ^
      "fn override => fn state => " ^
      "let val (b, (_, message)) = Sledgehammer_Select_Run.run_sledgehammer params mode output i override state " ^
      "in (b, (Sledgehammer.SH_None, message)) end);", Position.none)));

val lock = Synchronized.var "Sledgehammer_Select.lock" ();

in

(*the relevance filter that needs no learning: learning a large library takes minutes, too*)
val extra_params = if active then [("fact_filter", "mepo"), ("learn", "false")] else [];

fun run_sledgehammer params mode output i override state =
  if not active then Sledgehammer.run_sledgehammer params mode output i override state
  else
    (Synchronized.change lock (fn () =>
      if is_some (! compiled) then ()
      else Context.setmp_generic_context (SOME context) compile_all ());
     the (! compiled) params mode output i override state);

end;

end;
