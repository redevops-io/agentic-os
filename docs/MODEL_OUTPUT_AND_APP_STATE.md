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

A contract folder holds instruments that amend each other, and the passage that a question finds is often the base clause, not the amendment. Three modules handle this; none of them uses a model.

* `agentic_os/knowledge/amendments.py` (pure: lines in, edges and unresolved amenders out; it imports nothing of the application). An edge `(amender, target)` is verified only when exactly one line
  matches what the amending sentence names: a clause number (with an instrument title when it gives one), a subject with its old value, a signing date (with or without the year) that is the date in one other instrument's heading, a term it makes "the same as" another, the instrument it names by its title, or a figure it replaces inside an instrument it names. A line that
  defines the term in quotation marks is what an amendment of the term is about. An amender whose heading states an earlier signing date than the line it would amend is not linked to it (the reply says so in a note). Zero or several candidates make the amender unresolved. `all_dependencies` and `verify_dependencies` are the functions of Context Runtime's
  `context_planning.closure` (a test pins equality when a checkout is given in `CONTEXT_RUNTIME_CLOSURE`), so its closure can replace this half later.
* `agentic_os/knowledge/search.py` `scan_as_person` and `RagIndexer.scan_units`: every unit (paragraph, or clause when a file lays one clause per line) of the person's registered sources, read under
  the same lease and revocation checks as retrieval, asked again between batches; a registration that ends during the scan discards what was read.
* `agentic_os/knowledge/dependencies.py` decides what the app does with the edges.
  1. **Relevance.** An unresolved amender is relevant when it is itself an offered or closure line, when a line it might amend is one, when the words that say what it changes share a word with the
     question and with the offered lines, or when its own text shares a non-generic word with the question (words that only name the instruments, such as "lease", do not count). An amender that
     names an instrument that is not registered ("the Colocation Agreement", "Order Form No. 7") is relevant only if the words of that title are in the question. A marker word alone is never an amender.
  2. **Withhold.** A relevant unresolved amender (or a scan ended by a revocation) makes the reply quote nothing (`dependency_withheld`, reason `dependency_unresolved` or `dependency_scan_interrupted`).
     A model that was authorized is still asked and what it picks is discarded. With nothing relevant detected the reply is what it was.
  3. **Expand.** Lines connected to the offered ones by verified edges (up to three steps) that are not already offered are added to the offer as lines of their own passages: at most
     `MAX_DEPENDENCY_LINES` (6) and `DEPENDENCY_BUDGET_CHARS` (3600); a unit longer than a chunk cannot be offered whole. The model's own choice is still capped at `MAX_LINES`.
  4. **Complete.** After the choice (or, with no model, for all passages) the offered lines connected to what will be quoted are quoted too, as separate citations marked
     `selected_by: "runtime"` and `label: "RUNTIME-SELECTED"`, with exact `file:line`, and listed with their edges in `reply.dependency_added`. If a connected line was left out by a cap the reply
     is withheld (`dependency_incomplete`): an incomplete chain is not shown as if it were the whole.
  The app's text names only files and places (never a line of a document) and says that the match is by the words of the files, not which line is in force, and that nothing is ordered by date.
* The real-model gate (`verify_choice`, mirrored in `gate_retention.py`) accepts such a line only if it is an offered line reachable from a named line through edges that the gate itself recomputes from
  the saved request (the clause number that starts the other line, the file name that is the instrument title, the subject and old value, the heading date). What it cannot recompute is that no other
  line matched; that stays the product's claim.

What this does not find (`amendments.LIMITS`): an amendment worded without a section, a title, a subject with its old value, a signing date, or a "same as" (silent unless it overlaps the question
as an unresolved amender); a target that is only implied; instruments that are not registered; conditions and effective dates, which are not evaluated; any language but English.

## Tests

* `tests/test_model_claims_structure.py`: the decoder, the sentence for each reader state, quoting, the client.
* `tests/test_model_claims_sidecar.py`: through the real routes of a desktop app, with a model that lies, streams, is cut off, closes, errors, or answers while the
  state changes. The criterion is non-interference (the reply to a hostile output is byte-identical to the reply to an inert one) and where text sits, not a phrase.
* `tests/test_model_claims_paths.py`: the map of every module that asks a model.
* `packaging/acceptance/model_claims.py` (an installed sidecar over its socket, optionally a real model with every call metered) and
  `packaging/acceptance/model_claims_ui.mjs` (what a browser shows with the pinned UI).
