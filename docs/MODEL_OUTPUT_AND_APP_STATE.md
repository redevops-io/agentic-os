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

By construction: no character a model writes reaches any field of a Sidekick reply; the lines shown are a subset of what was offered, in document order; a state that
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

### Lines that the person's own files link to a chosen line (RUNTIME-SELECTED)

A contract folder holds instruments that amend each other, and the passage that a question finds is often the base clause, not the amendment. The application either offers and quotes what the files'
own wording connects to that passage, or it quotes nothing. It does not decide which provision is in force. No model takes part in any of this.

| Part | Where |
|------|-------|
| Edges and unresolved statements, by text matching (pure) | `agentic_os/knowledge/amendments.py` |
| What must be offered, or that nothing may be quoted (pure) | `agentic_os/knowledge/closure_decision.py` |
| The app's words, labels and citations | `agentic_os/knowledge/dependencies.py` |
| Reading every unit of the registered sources under the lease | `agentic_os/knowledge/search.py` (`scan_as_person`), `agentic_os/sources_rag.py` (`scan_units`) |
| The same decision recomputed from a folder and a question | `agentic_os/knowledge/recompute.py` |

**An edge** is verified only when exactly one line matches what the amending sentence names, in one of these forms: a numbered clause with the instrument's title, or without a title inside the one
instrument that the amending document's recital names; a subject with the old value it replaces, or the one line whose caption is that subject; a term that one line defines in quotation marks; "the A
shall be the same as the B"; "the instrument signed on" a full date; "`<Title>` is revoked". Statements of when an amending instrument takes effect or ends, and what satisfies or withdraws a condition
of it, are connected to it as supporting lines. Two instruments that change one line, neither amending the other, are a conflict. Every other sentence that reads like a change is unresolved.

**Nothing is quoted, and no model is asked**, in these cases (`dependency_withheld.reason`):

| Reason | When |
|--------|------|
| `dependency_scan_interrupted` | a registration ended while the files were read |
| `dependency_incomplete` | the files cannot be scanned; a scan cap was reached; a document that was meant to be read was not; the analysis passed its time budget or failed; an offered line is in no unit read; a line or sentence too long to read could bear on the question; a connected line does not fit the offer (6 lines, 3600 characters, 1000 per line) |
| `dependency_conflict` | a conflict that is connected to what is offered |
| `dependency_unresolved` | an unresolved statement that is relevant |

**Relevant** is defined in the docstring of `closure_decision.py`: the statement's line or a line it might change is offered or connected; its sentence shares a distinctive word with the question; the
subject, old value, clause number or caption it speaks of is in an offered line; or what it changes cannot be told and its instrument has offered lines. A statement about an instrument that is not
registered counts only when the question names it. With nothing relevant detected, retrieval and the reply are what they were.

**Otherwise** every line connected to anything offered is offered too, whole, before the model is asked, so that whatever the model picks can be completed. The model's own choice stays capped at
`answer.MAX_LINES`. After the choice (or, with no usable choice, over all passages) the connected lines are quoted as separate citations marked `selected_by: "runtime"`, listed with their edges in
`reply.dependency_added`.

**What the pinned screen shows.** It renders the reply text without line breaks, and for each citation its number, `locator` and passage. So the label is written into the locator
(`file:line · RUNTIME-SELECTED (added by the app, not picked by the model)`), runtime citations have their own numbers, and the text says in sentences how many lines the app added and which file and
line links to which. It does not rely on `label`, `selected_by` or `notes`, which that screen does not show.

**The real-model gate.** A case the app withheld is counted apart from the cases a model was asked about, never towards a floor of model calls or applied choices. The gate recomputes the decision from
the saved documents and question with the product's two pure modules, requires that no call was made and nothing was quoted, and fails a case that was quoted although that logic withholds it. For an
added line it also re-checks each claimed edge against the text of the saved request with its own code. Because the recomputation uses the product's logic, it shows that a run did what that logic says,
not that the logic is right; and the text check cannot show that no other line matched.

**What this does not find** (`amendments.LIMITS`): a change written with none of the words of change the extractor looks for (a new figure or a restated table that simply states new values); a subject
named by a synonym that shares no word with the question or an offered line; instruments that are not registered; whether a condition has happened or which provision applies on a date; any language
other than English. In those cases a superseded line can be quoted as it stands in its file.

**What it costs.** It abstains often where amendments are worded in forms it does not read. The analysis reads every unit for every question and has a 4 second budget, so a very large registered set
is withheld as incomplete rather than answered. A sentence in any registered document that reads like a change can cause an abstention.

## Tests

* `tests/test_model_claims_structure.py`: the decoder, the sentence for each reader state, quoting, the client.
* `tests/test_model_claims_sidecar.py`: through the real routes of a desktop app, with a model that lies, streams, is cut off, closes, errors, or answers while the
  state changes. The criterion is non-interference (the reply to a hostile output is byte-identical to the reply to an inert one) and where text sits, not a phrase.
* `tests/test_model_claims_paths.py`: the map of every module that asks a model.
* `packaging/acceptance/model_claims.py` (an installed sidecar over its socket, optionally a real model with every call metered) and
  `packaging/acceptance/model_claims_ui.mjs` (what a browser shows with the pinned UI).
* `tests/test_knowledge_amendments.py`, `tests/test_knowledge_dependencies.py`, `tests/test_gate_dependency_lines.py`: the edge forms, every path on which nothing is quoted and no model is asked, every
  possible choice among offered lines, and the gate's recomputation and accounting.
