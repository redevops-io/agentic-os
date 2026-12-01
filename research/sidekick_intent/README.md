# Sidekick intent classification with abstention (research prototype)

A study of replacing the lexical FAQ router (`agentic_os/stack_knowledge.py: answer_stack_question`) with an explicit intent + subject classifier that abstains by
default. Nothing in the product imports this package; the product files are untouched.

- `classifier.py`, `lexicon.py`, `spec.py`: the deterministic classifier (standard library). `spec.py` is the declarative part: per entry, cues, topical words,
  examples and counter-examples; `validate.py` checks them.
- `arbiter.py`: an optional local-model arbiter (menu-constrained choice, never writes the answer, never sees what the deterministic layer vetoes).
  The transport is injected; the harness uses a plain OpenAI-compatible client against an endpoint given on the command line.
- `corpora.py`, `data/`: the repo's own routing tests read as data, a new sample written independently of them, a second blind sample, and the written split.
- `harness.py`, `metrics.py`, `tables.py`: the comparison (`python -m research.sidekick_intent.harness --help`). Run it under `env -i` with only PATH, HOME and PYTHONPATH.
- Tests: `tests/test_sidekick_intent_proto.py` (no model, no network).
