#!/usr/bin/env bash
# poly_unshared.sh POLY ARG... : run Poly/ML so that a small heap is written without
# `ML_Heap.share_common_data`, which `isabelle build -b` calls before it writes a heap. Used as
# Isabelle's option `process_policy` (a command prefix of the ML process).
# That step walks through everything reachable, the library heaps included, so it costs 100-120 s
# even for one lemma. It only merges equal values: a heap written without it holds the same theories
# and theorems, but is larger by about the live data of the session itself (40 -> 92 MB for 47 MB,
# 49 -> 189 MB for a larger one). So it is left out only below LIMIT bytes of live data after a GC,
# about 1200 lines of proofs or 3000 lines of a program's definition.
LIMIT=24000000
share='ML_Heap.share_common_data ()'
share_if_large="(ML_Heap.full_gc ();
  let
    val stats = ML_Statistics.get ();
    fun size a = Value.parse_int (the (Properties.get stats a));
    val live = size \"size_heap\" - size \"size_heap_free_last_full_GC\";
  in if live > $LIMIT then ML_Heap.share_common_data () else () end)"
exec "${@//"$share"/"$share_if_large"}"
