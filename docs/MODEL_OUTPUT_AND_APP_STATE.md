# Model-written text and what the application says about itself

## Purpose

Sidekick answers questions about a person's documents and about how the application works. A model the person authorized can take part. A model can say
anything, in any language and format, including that nothing is waiting for approval while a request waits, so what it writes must never be a statement about
the application, even when it is labelled as unverified.

The rule is structural. It does not depend on recognising a false sentence.

* A model is a **chooser**. It is shown numbered lines cut from the person's documents (or numbered entries of the application's built-in help) and answers with
  identifiers only: `{"lines": ["1.2", "2.1"]}`. The application reads the identifiers it offered and ignores every other character of the reply.
* What is shown is composed by the application: the chosen lines **exactly as the file has them**, or the chosen help entry exactly as the application wrote it.
* What the application says about approvals is its own sentence, built from the shared reader of what waits (`agentic_os/projects/pending.py`), read after the
  model has answered, and shown first.
* Document text is never part of the reply's `text`. It is in `citations`, where a screen shows it as a quotation from a file.

## Implementation

| Part | Where |
|------|-------|
| Lines, the choice, how the reply is composed | `agentic_os/knowledge/answer.py` (`lines_of`, `select_lines`, `read_identifiers`, `selected_citations`, `selected_text`) |
| Help entries chosen by identifier | `agentic_os/sidekick_assistant.py` (`GroundedSidekick`) |
| The application's own sentence for each state of the reader | `agentic_os/projects/app_state.py` |
| An agent's or a person's words named inside the application's sentence | `agentic_os/quoting.py` (`one_line`, `quoted`), used by the priorities answer and the coverage notes |
| The model client: nothing partial is returned (a body cut short, `finish_reason` of `length`, `content_filter` or `tool_calls`) | `agentic_os/sidekick_assistant.py` (`OpenAICompatModel`) |
| Where the pieces meet | `agentic_os/projects_api.py` (`_knowledge_reply`, `sidekick_reply`, `_with_waiting_approvals`) |

### The reader's states

The sentence follows the five states of `Pending`. Only `ok` with nothing in it says that nothing waits.

| State | The sentence |
|-------|--------------|
| `ok`, nothing | nothing is waiting for you in Approvals |
| `ok`, some | the counts of what waits and of what can only be dismissed (never titles) |
| `stale` | the reader's own "cannot confirm", with what was waiting at the last good read, as last known |
| `unavailable`, `forbidden`, `unsupported` | the reader's own "cannot tell", with its reason, whether anything is waiting |
| the reader raising | `unavailable` |

The sentence carries the time it was read. `app_state` (state, whether it is authoritative, counts, reason, `read_at`, the sentence) is in the reply for a screen
that wants to mark an earlier answer as old.

### What a reply holds

* `text`: the application's sentence, one line saying that only that sentence states what is happening in the app, what the application says about the passages
  (the closest ones, not a checked answer; what it does not calculate; how much of a file it read), and, when a model chose, that the choice is not verified.
* `citations`: for each passage, the text exactly as the file has it. When a model chose lines, only those lines of each passage, in document order, with `[...]`
  where lines are skipped; `excerpt` is true and `lines` names them.
* `model_selected`, `model_selection`, `model_answer_withheld` (why a choice was not used), `provenance` (class `evidence`, or `app_help`), `app_state`.
* `dependency_added`, `dependency_left_out`, `dependency_withheld`: what the amendment check below added, left out or withheld.

### Amended provisions

A quoted provision is never shown as if it applied when the person's own files show that another line changes it (`agentic_os/knowledge/amendment_guard.py`).
Every registered file is read for statements that amend, vary, replace or revoke a provision (`agentic_os/knowledge/amendments.py`, text matching only, no model),
under the same registration checks as the search, so an amending document that retrieval did not offer is still seen. For the lines about to be quoted (the lines
a model chose, or every line of the closest passages):

* the lines that complete each amendment chain are added: the line that changes a quoted line, the line a quoted amendment changes, and the statements of when that
  amendment takes effect and what satisfies its condition. A chain counts as one unit, so the six-line limit on a model's choice never cuts it. Each added citation
  has `added_by_app` and a `because` written by the application, and the reply's text says that the application added them;
* when two lines change one quoted line and neither changes the other, when a change bears on a quoted line but cannot be matched to one line for certain, or when the
  chain does not fit one reply, nothing is quoted. The reply names the files to read together and why. For the closest passages only the affected lines are left out
  (`[...]`); the reply is withheld when no line is left;
* when no offered line could be quoted, no model is asked;
* a change that bears on no quoted line changes nothing.

Changes worded in a way the module does not recognise (a bare new figure, a synonym that shares no word with the question or a quoted line) are not detected; the
list is `amendments.LIMITS`.

## Why a chooser, and not labelled prose

The requirement is that a model's words cannot contradict what the application knows, even when they are labelled. Free prose can be kept only if something decides what its sentences mean,
and nothing here can: a phrase list does not cover a paraphrase, a negation or another language, and a second model that judges the first only detects.

| Alternative | What it guarantees | What it leaves open |
|-------------|--------------------|---------------------|
| Labelled model prose for document questions; the application composes every statement about state | the application's own sentence is always true | the prose is in the same reply and can still say "nothing is waiting" or "it was installed"; deciding that a question is about documents is not a guarantee (a document or a question can lead the model anywhere) |
| Model prose, with a judge model reading it | nothing: detection only | what the judge misses |
| Model prose in a separate panel labelled unverified | nothing about state | the label is the only defence |
| Model fills a closed schema (yes / no / not stated) that the application words | no model words are shown | the verdict itself can be wrong; not built, a possible extension |
| A chooser (this change) | no word a model writes is shown | the model's choice of lines can mislead (see below); prose answers (verdicts, summaries, translation) are gone |

The stricter design is needed because a structural guarantee is otherwise not possible for free text.

## What is guaranteed, and what is not

By construction: no character a model writes reaches any field of a Sidekick reply; the lines a model chose are a subset of what was offered, in document order, and
any other line shown is a line of the person's files that the application added and marked; a state that
is not an answer is never described as empty; the state is read after the model answers; `text` holds no document text.

Not guaranteed, and said so:

* A model chooses which of the person's lines to show. A chosen line can be an old note that says "nothing is waiting". It is shown as a quotation from that file,
  below the application's own sentence, never in the application's voice, and a line is a whole paragraph or a table row so that no sentence is cut.
* A quoted line is shown exactly as the file has it, including any control or direction-changing character in it. Such a character can only act inside the quotation
  block, and a screen that draws the block as a quotation keeps it there.
* The reader covers approvals. The application says nothing about what is installed or connected, and a model has no way to say it either.
* Words the application prints from records (a follow-up's record summary, a requester's name) are their writers' words. Where the application's own sentence names
  one, it is quoted on one line.
* Other model-written surfaces are not part of this change: the hosted applications' narrations, the hosted mission planner, and the text of an application definition
  that a person approved (`tests/test_model_claims_paths.py` lists every module that reaches a model endpoint).

## Tests

* `tests/test_model_claims_structure.py`: the decoder, the sentence for each reader state, quoting, the client.
* `tests/test_model_claims_sidecar.py`: through the real routes of a desktop app, with a model that lies, streams, is cut off, closes, errors, or answers while the
  state changes. The criterion is non-interference (the reply to a hostile output is byte-identical to the reply to an inert one) and where text sits, not a phrase.
* `tests/test_model_claims_paths.py`: the map of every module that asks a model.
* `tests/test_knowledge_amendment_guard.py`: chains completed, conflicts and unresolved changes withheld, no model call when nothing could be quoted, and the gate's
  check that added lines are declared and verbatim.
* `packaging/acceptance/model_claims.py` (an installed sidecar over its socket, optionally a real model with every call metered) and
  `packaging/acceptance/model_claims_ui.mjs` (what a browser shows with the pinned UI).
