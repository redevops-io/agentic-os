# Offline evidence order and repair selection trials

From the Agentic OS repository root, use a full history checkout with the project's pinned Context, Discovery and runtime-contracts packages. Install the native check tools listed in [the repair runbook](REPAIR_REVIEW.md). Run in a private directory with a new output path for every attempt.

```sh
umask 077
PYTHONPATH=.:apps python -m pytest -q tests/test_edge_sentinel_memory_trials.py
PYTHONPATH=.:apps python -m scripts.edge_sentinel_memory_trials artifacts/edge-memory-trials/new
```

Add `--model` to the second command with the approved local model already configured as for the repair trials. The model receives repository scenario names, labels in the history arms and reviewed repair menu descriptions and paths. Keep personal telemetry, source contents, credentials and private records outside this experiment. An unreviewed corpus hash stops the trial. The script reads historical labels as literals, constructs demonstration records in memory under a Context learning scope and writes only local evidence. It neither promotes lessons nor changes current detection rules.

## Interpretation

* Inspect `summary.json` for the source revision, model, controls, historical checks and actual held-out repair results. Confirm that it contains final scores before interpreting it. Initial snapshots can survive interruption. Check the XML evidence in `history` and `heldout`. Only a compatible choice proceeds to independent local checks. The menu includes the expected repair. This measures selection, with one strictly later target in the same repository. It cannot establish general transfer, live acceptance or protection.
* Compare `existing.json` and `stable_id.json` for 20 seeded whole-record permutations versus repeated original order. Both exclude identical token sets and use the frozen similarity cutoff. The nearest reference can change below that cutoff. Top-three overlap counts two empty lists as identical. Rank correlation needs two or more shared IDs. The stable variant resolves ties by a digest of the scenario name. The 52 distinct eligible inputs fall short of the weekly 100-case hypothesis. No event timestamps were shuffled.
* Inspect `detection.json` for the six archived demonstrations, queries, binary mapping decisions, misses, false alerts, unanswered counts, latency and pairwise differences. Later labels exclude token sets present in the initial revision. Chronology here refers to label publication. Current rules already cover this regression set. These results cannot establish discovery of new signals or field accuracy.
* The fresh, replayed and shuffled-label arms use the same query batches, menu and output budget. Shuffled labels are a deliberate negative control. Missing responses have no outcome. Pairwise deltas use only jointly answered queries. The bootstrap resamples queries, not permutations. Dependence within model batches and selective response limit interpretation. Unknown costs and token use remain unavailable.
* No labelled incident pairs are supplied. No linkage, investigation time or independent operational verification is inferred from a similar scenario. Preserve the incumbent until a later, independently labelled evaluation supports change.
