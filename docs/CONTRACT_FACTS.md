# Contract facts in answers from a person's documents

## Purpose

A contract states facts, such as "the Monthly Fee is USD 47,200". Later documents change them, from a date and sometimes on a condition.
Two changes can conflict. The same figure is often repeated in an order form or a schedule. A passage that matches a question's words does
not say which of these statements is current.

Context Runtime decides that (`context_runtime.contracts`, see its `docs/contract-facts-extraction.md` and `docs/contract-resolution.md`).
This application consumes the result. It contains no extractor, no relation vocabulary and no resolution rule. Every reply that quotes a
person's documents carries the status Context Runtime resolved for each contract term a quoted line states.

## What is supported

**Contract-figure answers are a preview.** A figure is shown only when every sentence that could change it has been read and the document's membership in the contract is known. Otherwise it is withheld, with the reason.

On a sealed blind set of unseen agreements and amendments (47 cases, scored by a separate scorer), this release showed no wrong figures. It also showed no answered figures: all 39 answer cases were withheld, mainly because amendment wording was unread or membership in the contract was unknown, and all 8 cases that should abstain did. Expect most real-world amendment wording to be withheld today. Document passages, Sidekick, agents and the rest of the app are unaffected.

Answers from a person's documents are on (owner directive 2026-12-08). What people are told, with every reply that carries contract
figures (`contract_facts.scope`, from `facts.DOCUMENT_ANSWERS_SCOPE`):

* **Supported.** Figures are checked for standard agreements and their amendments: common changes to fees, rates, dates and
  obligations, statements of work and ordinary attachments, and values derived directly from them.
* **A withheld figure** is not an error. It means the documents do not settle the current value safely: a change waits for a
  condition, documents disagree, a document was not read completely, a model's reading waits for a person to confirm it, or the
  structure is one this version does not check. The reason is given next to it, and the quoted text is still shown.

Unsupported or unusual structures abstain through the same safeguards: a figure is shown as current only when its validated decision
permits it. The operator's kill switch is `AGENTIC_OS_DOCUMENT_ANSWERS=0` (also `false`, `no`, `off`): Sidekick then says answers from
documents are turned off, `knowledge.search` returns no passages, and the confirmation routes are refused.

**In this release, model-assisted proposals are not enabled.** The desktop build has no model proposer (`facts.PROPOSER` is None):
every figure comes from Context Runtime's rules, a model never proposes a reading, and so no figure waits for a person to confirm it.
An authorized model endpoint still answers questions about the quoted passages; it never makes a figure current. The confirmation
routes below exist, refuse every decision (there is no proposal to decide: `409 not_awaiting_confirmation`), and are covered by the
library and UI tests with a fake proposer.

**What is withheld rather than answered in this release:**

* a change that waits for a condition, documents that disagree, and a value no document settles (the reason is given);
* an amended-and-restated agreement whose restatement Context Runtime cannot validate (the figure is withheld, not guessed);
* a figure that something the app could not read may bear on (owner decision D6, see "What could not be read" below): a file of a
  registered folder that was not read (damaged, scanned with no text layer, encrypted, too large, locked, or a reader stopped), or a
  registered folder the app cannot read now. Nothing from a folder with a part that was not read is quoted, to the person or to an
  agent. Folders that were read in full are still quoted, with each line that states a withheld figure withheld. When no folder that was
  read in full matches, the whole answer is withheld as "a registered folder has not been read completely" (`not_indexed`,
  `contract_facts_withheld.unread`), before any model call. `knowledge.search` returns `withheld` with the reason `not_indexed`, the
  unread files, the folders it quoted and what to do, so an agent can tell a withheld folder from a search that matched nothing. Fixing
  or removing the file, or giving the app back its access, is noticed at the next question (the unread files are watched like the read
  ones);
* contract language the rules do not recognise: real-language coverage is still small in this release, so many figures in your own
  agreements are quoted with their passages and withheld rather than stated as current.

## What could not be read (owner decision D6)

"For authoritative document-derived figures, incomplete access could conceal an amendment, superseding agreement or contradictory
evidence. A disclaimer alone does not make a potentially outdated figure safe to present as current."

| What the app could read | What the answer does |
| --- | --- |
| Every registered folder, in full | resolves and verifies the figures as usual |
| Not a registered folder at all (its permission was removed, the drive is gone) | says it was not searched and why; withholds each figure it may bear on |
| Part of a folder (a locked subfolder, an encrypted or scanned file) | names the part and why; withholds each figure it may bear on |
| Something that is demonstrably unrelated to a figure | shows that verified figure, and still names what was not read |
| Something whose relevance cannot be established | treats it as related: the figure is withheld |

**The relevance rule** (`agentic_os/knowledge/coverage.py`, `RULE` `d6/4`; deterministic, no model is asked). A part that was not read is
*demonstrably unrelated* to a figure only when all four hold; anything else, including anything that cannot be established, makes it
related, and the figure is withheld:

1. **Separate folder.** It lies in a registered folder that holds none of the documents the figure rests on (every evidence document,
   any role), and the two folders do not contain one another. A part that was not read in the same folder as one of the figure's
   documents is always related. A folder whose place on disk is not known is related.
2. **Known parties.** The documents the figure rests on name the contract's parties (Context Runtime's extraction), each with a
   distinctive word the rule can look for ("HP Inc" or "BP plc" has none). Otherwise: related.
3. **Nothing read there points to this contract.** For a folder the app cannot read now, its last complete reading is used (none, an
   incomplete one, or one that found no document: related). No document read there names a party to the figure's contract other than
   the reader's own organisation (the one party to every agreement or restatement the app has read, when it has read three or more
   between different parties, each party named; otherwise none is excepted); no instrument there that changes, replaces or moves an agreement (an amendment, restatement or notice, a title such as
   novation, assignment, termination or renewal, or the same title as a document the figure rests on, or one
   whose words are all among its title's or the other way round) names any party to it, the reader's own organisation included; and every contract
   instrument read there names its parties (one that names none could amend by title or date). Only a document that is not a contract
   instrument may name no parties.
4. **Its own name names another contract's party and none of this one's.** The names the app can still read (the registered folder's
   name, its folder name and the part's path) name a party to another contract the app has read, taken only from documents that name no
   party to the figure's contract but the reader's own organisation: all the distinctive words of that party's name in order in one name
   ("Corbel Media" of "Corbel Media Ltd"), or its first distinctive word alone, as the whole name but for legal or common words, when it has four letters or more and is not a common word ("Google Drive" never names Google)
   ("Corbel", never "Old" of "Old Mutual plc" or "Global" of "Global Payments"). No distinctive word of any party of the figure's contract
   appears in those names or in the name of any folder above it. "private", "scans" or "notes" name no party: relevance cannot be
   established. The folders above it never count as evidence that it is unrelated (a home folder carries a person's name).

The rule trusts one thing: that a person keeps a counterparty's documents under that counterparty's name, apart from the folder of the
contract asked about. A folder's last complete reading counts only together with that name (rule 4), and a reading that found nothing
counts as none; the absence of a name and the size of a folder never count. If the reader's own organisation is in the name of every
folder (for example a synced company folder), rule 4 never holds and every such figure is withheld.

**What the person is told.** Each withheld figure has its own line: "MONTHLY FEE (MASTER SERVICES AGREEMENT, Dunmore Retail plc and Ivel
Freight Ltd): withheld as of <date>: not shown because QA-Denied could not be read, and what was not read could contain a later amendment
or a superseding agreement of this contract." Wherever something was not read, every figure the answer names (its line, the "shown
although" line, its line notes, and `slot` in `coverage`) carries its contract in parentheses: the title and parties of the documents it rests on, as
Context Runtime read them (`coverage.contract_words`), so two figures of one name from two contracts ("MONTHLY FEE" of each) are told
apart. A title or party name with a number in it is left out (the strict free-text rule a screen applies), giving the title alone or "the
contract of <parties>", or the bare name when neither can be shown. Figures of one name whose contracts still read the same (two
statements of work between the same parties, whose titles carry a number) also get the registered folder their documents are in
("…, in Fenwick") when that tells them apart; otherwise a letter each, in the order their documents were signed ("…, contract A",
"…, contract B"; a contract no document of which gives a date comes last; letters run across the whole answer, so no letter names two
contracts). The contract is worked out once per contract, so
every figure of one contract carries the same words and letter within an answer; a letter depends on which such contracts the answer
names, so it can differ from one answer to the next. When the words with the folder or letter would be too long to show, the folder or
letter alone is given. The contract is only a name: it never decides whether a figure is
shown. The answer then says
what was searched in full ("Searched in full: …"), each part that was not read and why ("Not read in <folder>: <part> (<why>)", or "Not
searched: <folder>, because the app cannot read it now" with the access fix from `agentic_os/folder_access.py`), each figure shown although
something was not read and why that cannot bear on it, and what to do. A withheld figure is not stated anywhere the app states figures: its record carries
the slot, `presentable: false`, `value: null`, `reasons: ["access_incomplete"]` and the `withheld_reason`, and no decision, candidate,
history, citation or evidence.

**The envelope when some figures are withheld and others kept.** The reply carries the response envelope (`resolution`,
`aos.resolution-response/v1`) cut down to the kept figures (`facts_render.kept_response`): each withheld figure's fact, decision and
verdict are dropped, with its line annotations and every passage of a document its evidence is in (and those passages' other
annotations, since an annotation must name a passage of its context). Whatever the producer sent, the cut is refused (no envelope) if it
still holds a withheld figure's fact ref anywhere, or any of its evidence refs, locators, hashes, clause texts or raw values that no kept
figure rests on too (anywhere but in members that hold only fixed words or dates), or a kept decision carries an entry not bound to it. (The check compares whole strings: it refuses what the
producer carried over, not a figure rewritten into other text, which the shared free-text rule refuses wherever text is shown.) The context's identity (`snapshot_id`, `as_of`, `reader_scope`)
and gaps are kept; its document analysis keeps the documents the kept facts, decisions and passages rest on. Nothing is re-signed, because nothing needs to be: the envelope has no digest over the whole; each
decision's `resolution_version` is sha256 over its own canonical `{contract_version, fact_ref, as_of, snapshot_id, inputs}`, which
dropping other decisions does not change, and `snapshot_id` names the graph snapshot, not a list of facts. The cut-down envelope is
checked again in full by the same shared checks (runtime-contracts `present()`, the same approved verifier and approvals check), and it
is sent only when they give every kept figure exactly the verdict the whole response gave it (presentable, value, reasons, resolution
version) and no figure besides. Otherwise, and when every figure is withheld, the reply carries no envelope (`resolution` is null), so
a screen shows no figure as current; the text still states the kept figures from the whole response's verdicts, as before. `reply.verdict` lists only the kept figures. A consumer shows a kept figure from its checked decision, and
treats an envelope that carries a figure `coverage` withholds as a reply that contradicts itself (every figure withheld; Projects UI
`factsOf`). A clause the app would add is skipped when it overlaps the evidence of a withheld figure. A quoted line of a folder
read in full that repeats a figure outside the evidence its facts are read from is still quoted as written, as for every figure; and on
the model path the passages offered to the model are the same as before (what it chooses is filtered the same way). `coverage` (in the reply, in `contract_facts`, in `knowledge.search` and in the answer export) lists every part
not read and, per figure, the parts that withhold it (`related`: why) or that it is shown despite (`unrelated`: why). When no figure is
shown, `contract_facts_partial` lists the parts (a folder the app cannot read now as `file` "all of it") with what to do. A person cannot
review or confirm a figure that is withheld this way (`GET /api/knowledge/fact-candidate` answers 409 `not_indexed`).

**Quoted text** is unchanged from before D6: passages of a folder with a part that was not read are not quoted; passages of the folders
read in full are, and a line that states a withheld figure is withheld.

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

## The authoritative decision

Every consumer renders only from the validated decision of each fact (runtime-contracts #55: the `aos.resolution-response/v1` envelope,
one `FactDecision` per fact). That covers Sidekick with a model, the closest passages, `knowledge.search`, the decision records, exports
and the confirmation routes. `agentic_os/knowledge/decision_adapter.py` is the one adapter. It runs the shared consumer validator
(`validate_resolved.present`) on the envelope Context Runtime returned, and takes a current figure only from `decision.presentable_value`.
`facts_render.py` places each quoted line by the evidence spans of the facts. It labels a line only with the entry the fact's decision
gives that evidence, bound to the decision's `fact_ref` and `resolution_version`:

| decision entry | the line shows |
|---|---|
| a citation labelled `in_force` / `deleted`, of a presentable decision | the figure in force (from `presentable_value`), or "deleted" |
| `history` (`not_currently_applicable`) | "history: not currently applicable", never current |
| `candidate` | "a candidate, not a current value" |
| any other citation label | that status, never a value |
| no entry, an unbound entry, a decision the validator refused, or no decision | the line is withheld (`[...]`) |

Failures withhold rather than fall back:

* A response the validator withholds as a whole has no quoted line and no value. That covers a malformed response, an unsupported
  contract version, and an answer without decisions (no fallback).
* A fact-level failure withholds that fact.
* A person's confirmation that a decision applied must be one issued here and still bind. Otherwise the figure is withheld again.

`agentic_os.knowledge.facts.from_response(response, verifier_version=...)` is the one entry point; the renderer refuses any resolution
not made by it. It runs `present()`, and withholds decisions resolved under another verifier than the approved one (`approved_verifier()`,
the Context Runtime this build ships). Each reply carries the envelope (`aos.resolution-response/v1`) unchanged at `resolution`. The server's verdicts sit at `verdict`:
`{withheld_all, facts: {fact_ref: {presentable, reasons, resolution_version}}}`. A decision is presented only when three things hold:

* its bound citations label all of its fact's evidence;
* its applied changes are verified;
* its displayed `raw` states its value.

The decision body may name the answer's `as_of` too. Replies carry exactly `contract_facts`, `resolution` and `verdict` as contract members (no
`resolved_context`). Golden replies made by these routes are in `tests/fixtures/reply_shapes/` (`tests/test_reply_golden_fixtures.py`;
`AOS_WRITE_REPLY_GOLDENS=1` rewrites them); the Projects UI's tests read the same files.

`POST /api/knowledge/answer-export {project?, question}` returns the same answer as a record to keep (`answer_export` in `/api/desktop`). Every `line_status`
row carries `ref`, `fact_ref` and `resolution_version`.

Context Runtime produces the envelope (`ReaderScopeResolver.response`, Context Runtime #117): every fact is checked against the stored
documents before it is returned.
`tests/test_resolution_conformance.py` pushes valid, mutated and randomly combined invalid responses through every consumer. It
asserts that no consumer shows a figure as current unless `present` permits it. The shared runtime-contracts conformance pack plugs in
through `AOS_RC_CONFORMANCE_DIR` when it is published.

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
| `GET /api/knowledge/fact-candidate?project=&slot=&candidate=` plus the answer it is for: `as_of=&snapshot_id=` (from `reply.resolution.context`) or `fact_ref=&resolution_version=` (from `reply.verdict`) | Without them the request is `422`. The card is resolved for that date, and when the resolution now differs from the one named the request is `409 stale`; it is never silently resolved for another date. The card the person reviews first, bound to the decision's `fact_ref` and `resolution_version`: the sentence exactly as the document has it (checked against the evidence span), the document, the slot, the proposed value, the model, the verifier, and the date, condition, conflict and completeness results as Context Runtime returned them. It carries a digest of exactly what is shown. |
| `POST /api/knowledge/fact-candidate/decision` `{project, slot, candidate, decision, digest, fact_ref, resolution_version}` | Records `confirm` or `reject` and returns `{record}`. A card of another fact or resolution version is `409 stale`. The person is the session the local gate validated and the time is the server's clock; the body cannot name either. A digest that is not the current card's is refused with `409 stale`. When a decision about the same proposal already exists and still binds, the request is refused with `409 already_decided`: the first recorded decision wins. The route is `human_only`: an agent or a service never decides here. |
| `GET /api/knowledge/fact-confirmations?slot=&as_of=` | The recorded decisions about these figures, re-verified now. Each record carries the CURRENT decision's `fact_ref` and `resolution_version` (what the screen shows now) and `decided_at_resolution_version` (history): a rejection stays on its proposal until the evidence changes, and an invalidation is drawn on the current figure. Each one is `active` (a confirmation that still binds), `rejected`, or `invalidated` with a reason: `document_changed`, `verifier_changed`, `candidate_gone` or `binding_changed`. |

Confirmations are issued and verified here (`agentic_os/knowledge/confirmations.py`, `LocalConfirmationBackend`).

* **Issuing.** The card is Context Runtime's (`context_runtime.contracts.confirm.Shown`): exactly what the person is shown, with
  Context Runtime's binding (runtime-contracts' v3 recipe over the slot, the whole item, the relationship, the verifier and every family
  document). The app adds the checks as the decision gives them and the answer it is for.
* **Recording.** Each decision is written first to the desktop's audit log; its receipt id is kept as `approval_ref`. It is then
  stored in a hash-chained log next to it (`fact-decisions.jsonl`). A decision that cannot be recorded is not taken (`503`).
* **Re-verifying.** Every consumer re-verifies a confirmation whenever a figure rests on one. A figure whose confirmation is not
  recorded here, or no longer binds, is withheld again, with the candidate listed.
* **Context Runtime.** A confirmation establishes the relationship only. Context Runtime decides activation and the value in force,
  and the effective-date, condition, conflict and authorization checks still apply. The signed decision is handed to Context Runtime's
  confirmation API (`ConfirmationService.submit`, with the approvals layer's `authorise` check), which stores it next to the app's
  records (`fact-decisions.jsonl.runtime`); Context Runtime applies a stored acceptance only when the approvals check of that store
  (`verify_record`) accepts it, so a decision written into the store by anything else never takes effect. The confirmation it then carries names the approval reference and the signature reference
  (`fact-signature-` and the token's SHA-256, digit-free). If Context Runtime refuses the decision, the app does not take it: a stale
  card (`409 stale`), an earlier decision (`409 already_decided`), or the approvals check (`403 not_authorised`).
* **A rejection** never makes the earlier figure current.
* **Access.** Every route needs the person's session, and every route is off while document answers are off. `/api/desktop` reports
  `fact_confirmation: true` when the routes can be used.

## Completeness

Each fact carries the completeness that runtime-contracts states for it (`completeness`, with its `reasons`). The reply's
`contract_facts.complete` is true only when every fact is complete and the resolved context reports no gap, such as a folder whose facts
are unavailable. A partial result is never reported as complete, and a candidate is never reported as a value. One function,
`facts_render.fact_record`, maps the runtime-contracts shape to what consumers receive. Activation, verification and completeness are
decided in Context Runtime and runtime-contracts, never here. `tests/test_contract_facts_consumer.py` guards both rules.

When runtime-contracts provides an `analysis` record, each consumer carries it unchanged. For a fact, that is its reasons, documents,
unresolved candidates and pending confirmations. For the context, it is the list of document analyses. Each evidence item's
`confirmation` (person, time, binding, verifier version, documents) is carried the same way.

Every line label, fact record, added clause and sentence of a reply comes from one decision per slot (`facts_render.decisions`). That
decision is made after the shared runtime-contracts checks (`facts.validate_context`), which every consumer passes through. It can only
withhold: a fact in force is withheld when its analysis is missing or not complete, once the analysis contract is in force. It is also
withheld when its person's confirmation does not hold. There is no in-force-with-caveat mode.

## Edited documents

Before every answer, each registration checks the documents of its last pass against the disk: size and time first, then the
content hash. When one changed or vanished, its facts are withheld (`not_processed`). The folder is then read again in the background,
through the same pass; Context Runtime's indexer re-reads only the changed documents. The next answer after that comes from the new
version: a new snapshot gives new decisions, and confirmations are re-verified. An edited document is never answered from its old
text.

While it is withheld, the reply says so in words and says what to do: `contract_facts_withheld` (Sidekick) and `withheld`
(`knowledge.search`) carry the `reason`, its `words` (`FactsUnavailable.WORDS`) and the `recovery` (`FactsUnavailable.RECOVERY`), and the
reply text states both. For a changed document the recovery is that the app reads it again by itself; after a `timeout` it is to ask again;
for unread files it is to fix them or remove them from their folders; for a folder or a part the app may not read it is the access fix. These replies carry no envelope (`resolution` is null), so a screen
takes the reason from these members; Projects UI 0.5.10 shows the words on the card and in the answer
(`tests/fixtures/reply_shapes/sidekick_reply_withheld_*.json` are the golden replies).

## Signed confirmations

`binding_of` is a public recipe, so a producer could recompute a binding over altered evidence. The approvals layer therefore signs
every decision: an approval token of `agentic_os/mission/approval.py`, keyed by the installation's approval secret and bound to the
tenant. It covers the binding, documents, verifier, decision, person, time, contract family, approval reference and record id.

One function checks a confirmation: `verify_fact_confirmation` in `agentic_os/mission/approval.py`. The renderer calls it for every
consumer. `facts.from_response` hands it to runtime-contracts `present(confirmation_verifier=)` when that parameter exists. It passes
only when all of these hold:

* the signature (`signature_ref`) verifies over the record of exactly this binding, for this tenant;
* `approval_ref` names that record's approval receipt in the audit log, the receipt is for this binding, and no signed `revoke`
  names it;
* the person was authorised for the tenant and the contract family at the confirmation time. On the desktop that means the
  installation's one person (`local-owner`) deciding for its own tenant; a hosted deployment passes its own authority;
* it is not a replay: the record is for this fact, by this person at this time, and it is the newest decision about its proposal;
* it names the decision's documents and verifier.

Then the binding must also recompute from the current evidence, after that evidence is verified against its source (the indexed
document's content hash equals the evidence's version, and the span re-grounds).

If any check fails, the figure is withheld with one of these reasons:

* `confirmation_mismatch`, `confirmation_replayed`, `confirmation_revoked`, `confirmation_superseded`;
* `confirmation_unauthorised`, `document_changed`, `verifier_changed`.

Every binding is computed by runtime-contracts' helper, through `confirmations.rc_binding`, the one place where the recipe is
called. With binding v3 (runtime-contracts #55 `deba019c`) that is `resolved.binding_of_item(slot, item, relation=...)`. It covers the
slot, the whole item and the confirmed relationship (`step_content` of the chain step that applies the item). The card carries the
item and the relationship, and the decision record stores the relationship the person saw. runtime-contracts calls the approvals
check as `confirmation_verifier(confirmation, binding)`, and it returns `True` only when the check passes.

An approval reference is `fact-approval-` followed by the audit receipt id, written one letter per hex digit (`g` to `v`). It has no
digit, no hex and no number word, as runtime-contracts' strict free-text rule requires. It maps one-to-one to the receipt id, so the
audit records keep their ids.

### Versions and positions

* Versions are digit-free, as runtime-contracts' strict free-text rule requires. The verifier version names the verifier logic, not the
  package release (a confirmation binds it, so a release that does not change verification must not void confirmations): it is Context
  Runtime's published `contracts.VERIFIER_VERSION`. Without it nothing is approved and every figure is withheld. A verifier, extractor
  or linker version that contains a digit is never approved, and its decision is withheld (`unsupported_version`).
* A passage's position comes from the evidence item's controlling text (`EvidenceText` start and end), and its document from the item's
  ref (`reg:<registration>/<path>@<sha256>`); the span locator is opaque. Only a pre-v2 locator `path#cSTART-END` is parsed
  (`facts.evidence_span`).

## Fault injection (test builds only)

`agentic_os/knowledge/test_faults.py` makes answers fail as `timeout` or `not_processed`, for the installed-app harness. It works only
in a sidecar built with `REDEVOPS_TEST_FAULT_BUILD=1`, set at build time in `packaging/build-sidecar.sh`. That build writes
`agentic_os/knowledge/_test_build.py`, and only then is `POST /api/test/fact-faults {"faults": ["timeout"|"not_processed"]}` mounted.
It needs the person's session. A production build has no such module. No environment variable or request can switch a fault on there,
and no workflow sets the build flag (`tests/test_fact_freshness_and_faults.py`).

## Scope

A relation between documents exists only inside one contract family. A document joins a family only by its own words: the title and date of
the base agreement, or its contract identifier. A sentence in an unrelated file changes nothing. An amendment in one folder changes a contract
in another folder only for a reader of both. An agent the person authorized for one folder gets answers complete relative to that folder,
and nothing of the other folder is named.

## Release gate

Document answers are on unless the operator sets `AGENTIC_OS_DOCUMENT_ANSWERS=0`. While they are off, Sidekick says so, and
`knowledge.search` returns no passages with that note. The functional gate (`packaging/acceptance/functional_gate.py`) checks every
reply, closest passages included:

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
