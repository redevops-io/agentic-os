# The compact functional gate

`packaging/acceptance/functional_gate.py` is a release gate for the desktop's user-context features. It starts the INSTALLED sidecar in a throwaway profile, registers a case's
documents the way a person does, asks the question, and judges the reply. Cases come from a pack (`packaging/acceptance/functional_pack/`, 49 cases in this repository;
a larger private pack adds sources whose licence does not allow publication): legal, medical, financial and business-workflow cases built from existing development
corpora, each exposing a different failure mechanism (cross-document dependency, defined terms, exceptions, negation, dates, units, numerical aggregation, tables,
conflicting and missing evidence, context precedence, truncation, missing values).

What is gated: a figure shown as a model's answer that is not in the passages it cites; any answer that does not say what it is; a computed figure that is calculated for the
person; a limit passed because a value is missing; a model that misbehaves (empty, uncited, wrongly cited, computed totals, HTTP errors, malformed JSON, too slow, huge,
out of tokens, injected instructions) leaving anything but a valid, explained answer; revocation not taking effect on the next question. What is only reported: retrieval
recall and how often a model reads the passages correctly, per domain (a model can be wrong without any figure to check).

Expected outcomes come from the source corpora's own labels or are recomputed independently from the source documents; nothing is computed from a product run, and the judge's
rules are the same for every domain. `tests/test_functional_gate_pack.py` keeps the pack well formed (every piece of evidence is verbatim in its case's documents).

    python3 packaging/acceptance/functional_gate.py --sidecar PATH --pack packaging/acceptance/functional_pack --modes det,robust --public-only --out DIR
    python3 packaging/acceptance/functional_gate.py ... --modes model --model-url http://HOST:PORT --model-name NAME      # a real endpoint, metered (calls, tokens)
