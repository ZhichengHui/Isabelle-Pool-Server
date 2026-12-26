(* Unproved.ML — which theorems of a theory, and of everything it imports down to Pure, were made
   without a proof: by `sorry`, or with quick_and_dirty or skip_proofs, in a file or in a heap. All of
   these leave the oracle Pure.skip_proof in the theorem's derivation, so the kernel knows it, whoever
   built the heap and however. Asked by proof_facts.scala before a file is called clean. *)

signature UNPROVED =
sig
  val theorems: theory -> string list
end;

structure Unproved: UNPROVED =
struct

(* serial of a proof node -> whether the oracle is in it or below it. Nodes never change, so what was
   seen once stays valid: a second question, or one that was cancelled, goes on from here. *)
val seen = Synchronized.var "Unproved.seen" (Inttab.empty: bool Inttab.table);

fun skipped (PBody {oracles, thms, ...}) tab =
  let
    val _ = Proofterm.join_thms thms;
    val here = exists (fn ((name, _), _) => name = "Pure.skip_proof") oracles;
  in
    fold (fn (i, node) => fn (bad, tab) =>
      (case Inttab.lookup tab i of
        SOME b => (b orelse bad, tab)
      | NONE =>
          let val (b, tab') = skipped (Future.join (Proofterm.thm_node_body node)) tab
          in (b orelse bad, Inttab.update (i, b) tab') end)) thms (here, tab)
  end;

(* Equations that HOL's Quickcheck makes for its test generators, with that oracle: code only,
   every datatype has them. *)
val generators =
  ["exhaustive_", "full_exhaustive_", "narrowing_", "random_", "bounded_forall_", "partial_term_of_"];

fun generated name =
  (case rev (Long_Name.explode name) of
    "simps" :: f :: _ => exists (fn p => String.isPrefix p f) generators
  | _ => false);

fun theorems thy =
  let
    fun check (name, ths) (bad, tab) =
      let
        val (b, tab') = fold (fn th => fn (b, tab) =>
          let val (b', tab') = skipped (Thm.proof_body_of (Thm.transfer thy th)) tab
          in (b orelse b', tab') end) ths (false, tab);
      in (if b andalso not (generated name) then name :: bad else bad, tab') end;
    fun part [] bad = rev bad
      | part facts bad =
          let
            val (now, later) = chop 5000 facts;
            val (bad', tab) = fold check now (bad, Synchronized.value seen);
            val _ = Synchronized.change seen (K tab);  (* of two at once, one may do some work again *)
          in part later bad' end;
  in part (Facts.dest_static true [] (Global_Theory.facts_of thy)) [] end;

end;

(* How many there are, then the names of the first 20. *)
val _ =
  Query_Operation.register {name = "isabelle_pool_server_unproved", pri = 0}
    (fn {state = st, writeln_result, ...} =>
      let val found = Unproved.theorems (Proof_Context.theory_of (Toplevel.context_of st))
      in
        List.app writeln_result ("count=" ^ string_of_int (length found) :: take 20 found)
      end);
