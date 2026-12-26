#!/usr/bin/env bash
# poly_unshared.sh POLY ARG... : run Poly/ML without `ML_Heap.share_common_data`, which
# `isabelle build -b` calls before it writes a heap. Used as Isabelle's option `process_policy`
# (a command prefix of the ML process). That step walks through everything reachable, the heaps of
# the libraries included, so it costs the same 100-120 s for one lemma as for a whole project.
# It only merges equal values: what the heap contains, and what was checked, is the same.
share='ML_Heap.share_common_data ()'
exec "${@//"$share"/()}"
