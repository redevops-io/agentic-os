# Contract facts in answers from a person's documents

## Purpose

A contract states facts, such as "the Monthly Fee is USD 47,200". Later documents change them, from a date and sometimes on a condition.
Two changes can conflict. The same figure is often repeated in an order form or a schedule. A passage that matches a question's words does
not say which of these statements is current.

Context Runtime decides that (`context_runtime.contracts`, see its `docs/contract-facts-extraction.md` and `docs/contract-resolution.md`).
This application consumes the result. It contains no extractor, no relation vocabulary and no resolution rule. Every reply that quotes a
person's documents carries the status Context Runtime resolved for each contract term a quoted line states.

## Where it happens

| When | What | Where |
|---|---|---|
| A folder is registered or registered again | The indexing pass that writes the passages hands every document it read to `ContractIndexer.index`. The facts go to the registration's `session_document` graph scope, next to the passage index. If the facts cannot be written, the passages are rolled back too. A file that could not be read makes the registration's facts unavailable. | `agentic_os/knowledge/fts_store.py`, `agentic_os/knowledge/facts.py` (`FactsIndex`) |
| Remove, sign-out, expiry, shutdown | The graph scope is dropped together with the passages (`ContractIndexer.revoke`). | `FtsStore.drop` |
| A question | The reader scope is the set of registrations the reader may read now: the person's own, or the ones the person authorized for one agent. `ReaderScopeResolver` links that set when it or a member's snapshot changes, not for every question. `context()` returns the runtime-contracts `ResolvedContext` for the question's terms and the retrieved passages. It uses one snapshot and the question's date ("as of 2026-06-30"), or today if the question gives none. | `agentic_os/knowledge/facts.py` (`resolve`) |
| The reply | One renderer turns the `ResolvedContext` into quoted lines with their statuses, the app's own sentence per fact, and the clauses that decide a fact when no quoted line shows them. | `agentic_os/knowledge/facts_render.py` (`render`) |

Every consumer that shows document text uses the same two functions and passes on the structured `ResolvedContext`:

* Sidekick with a model: the lines the model chose.
* Sidekick without a model, or when a model's choice is not used: the closest passages.
* `knowledge.search` for connected agents, over the agent's own reader scope.

## Rendering

The obligations come from runtime-contracts `RENDERING`:

| Status | Lines | Value shown as current | The reply says |
|---|---|---|---|
| `in_force` | shown | yes | the value in force as of the date, the document it comes from and the changes applied. For an amended contract, the disclosed limit: a document that words the term differently, with no change wording, may not be recognised |
| `deleted` | shown | "none" | that the term was deleted |
| `superseded` (a line) | shown, labelled | no | which document replaced it, and from when |
| `conditional` | shown, labelled | no | that a change waits for a condition the documents do not say was met; the candidate values |
| `conflicted` | shown, labelled | no | that the documents change it differently and nothing says which prevails; the candidates |
| `unresolved` | shown, labelled | no | that a change may apply and which provision it changes cannot be told |
| `not_stated` | shown | no | closest passages, not a checked answer |
| `incomplete` | withheld (`[...]`) | no | why: a document of the contract was not read completely |

A model only chooses lines. Whatever it chooses, the statuses come from the `ResolvedContext`. A chosen line that a later document replaced
is labelled superseded, and the clause in force is added beside it (`status_override_prevented`). A chosen line of an incompletely read
contract is withheld. If every line a question found is withheld, no model is called. If facts cannot be resolved at all (component not
installed, the documents changed twice during the answer, an error), no line is shown, and the reply says why.

## Model-proposed figures (owner decision D-A7)

A figure that a model proposed (Context Runtime's model-assisted extraction) is never in force by itself. Until a named person confirms it,
its slot is withheld. The fact still carries the proposed candidate: its value, the document and sentence it comes from, and its
verification state (`proposed`). The confirmation state is `awaiting_confirmation`. Once a person confirms it, the slot is in force,
the controlling evidence is `verified_human`, and the confirmation state is `confirmed_by_person`, with the confirming id. Context
Runtime voids a confirmation when a family document or the verifier version changes. This application only renders what it is given.

Every consumer carries this record: Sidekick (`contract_facts.facts`), the closest passages and `knowledge.search`. Each fact holds
`candidates`, `uncertainty`, `confirmation` and `evidence`, with each item's verification state and extractor. The full
`ResolvedContext` is passed alongside. No consumer reduces such a fact to a bare "withheld". No export, record or approval card
quotes document text.

### Confirming a model's proposal

The installed app has three routes for the person to confirm or reject a proposed figure (`agentic_os/projects/facts_api.py`):

| route | what it does |
|---|---|
| `GET /api/knowledge/fact-candidate?slot=&candidate=` | The card the person reviews first: the sentence exactly as the document has it (checked against the evidence span), the document, the slot, the proposed value, the model, the verifier, and the date, condition, conflict and completeness results as Context Runtime returned them. It carries a digest of exactly what is shown. |
| `POST /api/knowledge/fact-candidate/decision` | Records `confirm` or `reject`. The person is the session the local gate validated and the time is the server's clock; the body cannot name either. A digest that is not the current card's is refused with `stale`. The route is `human_only`: an agent or a service never decides here. |
| `GET /api/knowledge/fact-confirmations?slot=` | The recorded decisions about these figures, each with the state Context Runtime gives it now: `active`, or `invalidated` with the reason when a document or the verifier changed. |

A confirmation establishes the relationship only. The figure is in force when Context Runtime resolves it so; the effective-date,
condition, conflict and authorization checks still apply. Every route needs the person's session, and all of them are off while
document answers are off. `/api/desktop` reports `fact_confirmation: true` only when a confirmation backend is present. The backend is
Context Runtime's person-confirmation API; this build has none yet, so the routes answer `unavailable` and the screen offers no
control.

## Completeness

Each fact carries the completeness that runtime-contracts states for it (`completeness`, with its `reasons`). The reply's
`contract_facts.complete` is true only when every fact is complete and the resolved context reports no gap, such as a folder whose facts
are unavailable. A partial result is never reported as complete, and a candidate is never reported as a value. One function,
`facts_render.fact_record`, maps the runtime-contracts shape to what consumers receive. Activation, verification and completeness are
decided in Context Runtime and runtime-contracts, never here. `tests/test_contract_facts_consumer.py` guards both rules.

## Scope

A relation between documents exists only inside one contract family. A document joins a family only by its own words: the title and date of
the base agreement, or its contract identifier. A sentence in an unrelated file changes nothing. An amendment in one folder changes a contract
in another folder only for a reader of both. An agent the person authorized for one folder gets answers complete relative to that folder,
and nothing of the other folder is named.

## Release gate

Document answers are off unless `AGENTIC_OS_DOCUMENT_ANSWERS=1`. They stay off for people until the integrated qualification passes. While
they are off, Sidekick says so, and `knowledge.search` returns no passages with that note. The functional gate
(`packaging/acceptance/functional_gate.py`) turns them on and checks every reply, closest passages included:

* superseded-as-current = 0;
* wrong-value-in-force = 0;
* forbidden edges = 0.

It reports withheld replies beside the correct and wrong outcomes. It also measures each of these separately:

* correctness;
* coverage: a right value in force on answerable cases;
* abstention, on answerable and on must-abstain cases;
* the human-confirmation burden.

## Tests

`tests/test_contract_facts_consumer.py` covers:

* the ownership guard;
* the bypass tests;
* every status through every consumer;
* restatements;
* cross-folder scoping;
* the lifecycle: new version, deletion, revocation, agent authorization and the reader-scope cache;
* the off-by-default switch.
