# Relationship memory

Status: **not released.** It is in the next release's line, not in desktop 0.1.8, and it needs the graph contracts of `runtime-contracts` (`aos.graph/v1` and its SQLite
provider, redevops-io/runtime-contracts#47 and #48), which the 0.1.8 build does not pin. Without them the feature reports `available: false` with a reason and nothing
else in the app changes.

Relationship memory is what a person lets the app remember about how they work: the preferences and decisions they wrote down, the follow-up steps they applied, and
notes the runtime made about their applied work. It is kept in graphs the person owns, in their own user folder, **off until they turn a category on**. It is a
different thing from the graphs the app may derive from documents the person registered.

## Two kinds of graph that never meet

| | Session-document graph | User memory |
|---|---|---|
| Scope kind (`aos.graph/v1`) | `session_document`, keyed by the registration | `user_memory`, keyed by the owner and the category |
| Derived from | a folder the person registered | what the person wrote, did and was shown (recorded while a category is on) |
| Stored in | a private temporary directory (`aos-session-graphs-*`), one store per registration | `<your context folder>/relationships/graphs/`, one file per category |
| Ends when | the folder is removed, the session ends or expires, the app closes or restarts (`DesktopSources._drop_derived`) | the person deletes it, turns the category off, or its retention lapses |
| Retention | none (it ends with the registration) | explicit, per category, 1 to 3650 days, counted from each item's recording time |
| Code | `agentic_os/knowledge/session_graphs.py` | `agentic_os/user_context/relationships/` |

Removing a folder never touches user memory. Deleting user memory never touches a session graph. The two use different directories, different scope kinds and different
code paths; `tests/test_relationship_memory_core.py` and `tests/test_relationship_memory_api.py` pin both directions.

## Four kinds of memory, never mixed

Every item belongs to exactly one kind. The kind decides what the item may be used for, how long it is kept by default, and what deleting it implies. Each kind has its own graph
scope (its own file), and the kind is shown on every item, in the state, in the answers an agent gets and on every line a model is shown.

| Kind (`kind`) | Authority | Categories | Default retention (ceiling) | Deleting it |
|---|---|---|---|---|
| `user_declared` | **authoritative**: you stated it (an entry in Your context) | `preferences`, `decisions` | 365 days (3650) | by item, source, range, category; deleting an entry in Your context does not delete its memory and the reverse |
| `evidence_backed` | **evidence-bound**: a relationship read from a document or record you authorized, with a citation (source, version, content hash, place, digest of the verbatim quote); only as good as that evidence | `evidence_relationships` | 90 days (3650) | by item or by the source document; **when the registration it came from ends**; also when the provider's own limit lapses |
| `episodic` | **record of events**: what happened (a step you applied), time-stamped; not a statement of what you want | `workflow_history` | 90 days (3650) | by item, source or range; also when the provider's own limit lapses |
| `learned` | **hint**: inferred by the app; low authority | `runtime_learning` | 30 days (365) | by item or source, when retention lapses, and **with the evidence it cites**: a learned note whose evidence reference names a source of this memory is removed when that source is removed or lapses |

Evidence-backed relationships are recorded only by `RelationshipMemory.record_evidence_relationship(...)`, which refuses unless the source is authorized right now (the installed app asks the
live registrations), the relation is a document or record relation (`core.depends_on`, `core.cross_references`, `core.exception_to`, ...), and the citation is complete. Nothing in the app calls it
yet (no extractor), so the category is empty until one does.

**What was derived from a registered document ends with its registration.** When a registration is revoked (the folder is removed, the person signs out, the session expires, the app shuts
down), `DesktopSources._drop_derived` tells memory (`RelationshipMemory.source_revoked`), which deletes the evidence-backed items derived from that source, the learned notes that cite them,
then scans the files. At start-up, evidence-backed items whose source is not authorized now (nothing is, after a restart) are removed the same way. What stays: what you wrote (user-declared),
episodic records of events (ids only, nothing from the document), and anything you imported and switched on yourself. A registration ending still never touches user-declared or episodic memory,
and a session-graph drop never touches user memory (the two stores stay separate). No per-agent withdrawal applies: an agent's choice is of memory categories, not of documents.

**A learned observation is never silently promoted.** It is shown only as a labelled, cited, low-authority hint (`hints` beside `factors` in the follow-up's `memory` object; lines tagged
`[memory:learned:...; authority: hint]` for a model), and no code path turns one into

* a **constraint or preference**, except you, explicitly: `POST /api/memory/relations/runtime_learning/items/{edge_id}/promote` with `{to: "constraint"|"preference", confirm: true, reason, entry}`
  writes an ordinary entry in Your context **as you** (`entry` is what you wrote; nothing is copied from the note), and records who, when, which observation and why, in both audits;
* a **grant**: refused, always. Grants are given on the agent's screen;
* a **fact**: refused, always. A fact comes from an application's own record or a document with its evidence.

`tests/test_relationship_memory_kinds.py` has one test per refusal, a static check that only `promotion.py` can write into Your context and that nothing in the package imports grants,
authority or the resolver, and a check that `followup.propose` and `apply_steps` take no memory parameter.

## What is recorded

Five categories (four kinds, above), each its own graph scope (its own file, its own retention), each **off by default**:

| Category | Recorded from | Relation types | Default retention |
|---|---|---|---|
| `preferences` | a *preference* entry in Your context, saved or switched on while the category is on | `core.prefers` (you to the value), `x-agentic-os.preferred_for` (the value to the workflow, application or everywhere it applies) | 365 days |
| `decisions` | a *rule* or *objective* entry in Your context | `core.decided`, `x-agentic-os.decision_for` | 365 days |
| `evidence_relationships` | `record_evidence_relationship(...)` from an authorized document or record | the document and record relation types of the graph contract (`core.exception_to`, `core.depends_on`, ...) | 90 days |
| `workflow_history` | a follow-up step you applied (never one that was only proposed, never a replay) | `x-agentic-os.followed_up` (workflow to the record it produced), `x-agentic-os.applied_after` (the record to the one that triggered it), `x-agentic-os.concerns` (the record to a business identity, by opaque id) | 90 days |
| `runtime_learning` | `RelationshipMemory.record_learning(...)`, called by the runtime | `x-agentic-os.learned_from` (the note to its evidence), `x-agentic-os.about` (the note to the workflow or record it is about); `core.observed_outcome` and `core.caused_failure` are declared and not recorded yet | 30 days |

Terms, notes and conventions are not recorded. Nothing is recorded about what happened before a category was turned on, or while it is off. A follow-up record is stored by
**id only** (`record/<app>/<collection>/<id>`): no field of any record is copied into memory. A value that looks like a credential is never recorded.

**Every edge carries provenance:** the source (`user-context:local/<entry id>`, `followup:<app>/<record id>`, `learning:<provider>/<digest>`), the source version, a content
hash, where in the source it is grounded (the entry id and version, or `proposal:<id>#<step>`), who or what recorded it (`human`, `rule` or `model`, with an id and version),
a confidence, the recording time and, derived from the category's retention, the time it will be removed.

**No silent learning.** `record_learning` refuses without a `reason` (10 to 300 characters; kept with the note and shown wherever the note is) and an `evidence_ref` (what a
person follows to check it), and without the extractor's kind, id and version. A note made by a model is always recorded as *partially* extracted, whatever the caller says.

**Provider terms.** An item sourced from a provider is tagged with the provider and the connection it came through (`followup:<provider>#<binding>/<id>`; `provider` and `binding`
in `data_use` on every item; `local` for what you wrote). The provider's terms are the `ProviderPolicy` of `runtime_contracts.integration` (I-1, runtime-contracts#49), read through the
`policies` argument of `RelationshipMemory` (a callable or a list of policy objects; only `.restricted` and `.data_use` are read, so nothing imports that package). The data-use class that governs
each kind: `derived_relationships` for evidence-backed, `execution_traces` for episodic, `runtime_learning` for learned (`embeddings` for any embedding index); what you wrote has none. Then:

* **Learning and embeddings are excluded by default.** `learning_view(category)` and `embedding_candidates(category)` are the only entrances meant for a learning pipeline or an embedding index (nothing in the app
  calls either). They return nothing unless you allowed `learning` for the category, nothing from a restricted provider unless you also allowed `restricted_sources`, and, for a provider with a
  policy, only what its policy allows (`learning_allowed` for that data class, which the contract requires a recorded basis for). A restricted provider's policy can never allow training.
  Without a policy for the provider, only your own settings decide, and the built-in list of restricted providers (`reddit`) applies.
* **A provider's retention limit applies to its items.** An item whose provider limit is shorter than the category's expires at the shorter date (`expires_at` shows it, `provider_retention_days` says why);
  it is removed from the files before anything reads. A provider whose terms say *do not retain* (`retention_days: 0`) gets nothing recorded.
* **Not wired in the desktop app yet:** the app does not load a provider policy table and does not map applications to providers, so today every follow-up item is tagged with its application id as
  the provider and no limit applies. The seams (`policies`, `app_provider`) are tested with policy-shaped objects and, when `RUNTIME_CONTRACTS_I1` names a checkout of #49, with the real classes.

## What you can do

Inspect (list, search, explain where an item came from), correct (an edit in Your context is a new version: both versions stay, dated), delete (one item, a source, a time range,
a category, everything), set retention per category, export and import, and decide which categories a connected agent may read. Every route is the person's own session only.

* **Delete** reports `verified` and `remnants`: after the deletion the provider's own files for that scope are scanned for the removed ids and texts, and any file that still
  holds one is named. Deletion runs with SQLite `secure_delete` on and truncates the write-ahead log. Deleting a category's everything, turning a category off and "Remove all
  my context" drop the scope's files and list the directory to check nothing of it is left.
* **Every place a copy lives.** The app keeps memory in exactly these files, all under `<your context folder>/relationships/`: one SQLite database per category (the primary store, its indexes, and its
  write-ahead log and shared-memory files), the settings file and an audit that holds ids and counts, never content. There is no cache file, no embedding or search index, no DuckDB file and no backup
  copy (exporting returns the pack to you; a file you save from it is yours and outside the folder). A deletion or expiry removes the rows with `secure_delete`, truncates the write-ahead log, removes
  nodes nothing refers to, removes the learned notes that cited the removed evidence, and then **scans every file under the folder** for the removed ids and texts; `remnants` names any file that still
  holds one. Tests do the same scan after each kind of deletion, after retention expiry, after a provider-limit expiry, and plant a stray copy to show the scan finds it.
* **What it cannot reach.** Deleting files is not a secure wipe of the medium: file-system journals, SSD wear levelling and freed blocks, operating-system backups (Time Machine, File History, volume
  snapshots), cloud sync of your home folder, and anything you exported and saved are outside the app. The state says so.
* **Turning a category off deletes what it holds** (and asks for `confirm_delete: true` when it holds anything). Turning it on again starts empty.
* **"Remove all my context"** also removes the relationship memory, and its answer carries `memory: {edges_removed, remnants, verified}`.
* **Retention:** an item is hidden from every read the moment it is older than the period, and removed from the files on the next sweep (state reads, retention changes and recording
  all sweep). A shorter retention removes what is older at once; a longer one does not bring removed items back.
* **Export / import:** `aos.graph-pack/v1` (a manifest and canonical lines, tamper-evident). Importing needs the category on, shows a review first (writes nothing), and every
  imported item arrives **switched off**, marked with the pack digest, with **no coverage**: it is never reported as complete. The person switches items on with a reason.

## What is guaranteed, and what is not

A traversal answers three different questions and never mixes them:

| Field | Means | Does not mean |
|---|---|---|
| `exact` | the traversal looked at everything within its bounds over the edges **stored**; nothing was cut by depth, node count, edge work, time or budget | that the stored edges are right, or that everything that happened was recorded |
| `complete` | `exact`, every starting point exists, and **every source that contributes to the category** was completely extracted for **every** relation type asked about | that the extractor's "complete" is true; a source with no coverage record is *unknown*, not complete |
| `semantic_verification` | always `not_claimed` | anything about whether an edge is true |

So a small, exact answer over a partly extracted category is `exact: true, complete: false`, with `gaps` saying which source and relation. **One partially extracted source makes
every answer from its category not complete** until that source is deleted (a secret-looking entry that was refused, an entry too long to show, any model-made note, an imported
item). That is deliberate: the app does not claim complete evidence from a graph it knows it did not completely extract. Every answer, API response, cited factor and line shown to a
model carries `exact`, `complete`, the `gaps`, the sentence `statement`, and `semantic_verification`. Requests are bounded by the contract's caps (depth 8, 10,000 nodes, 10 s,
100 seeds); a request above a cap is lowered and `clamped` says so; a request cut short says why in `truncation_reasons`.

Not guaranteed: that memory is a complete history of what you did (it holds only what was recorded while a category was on); encryption at rest (the folder is private to your
account by permissions, like the context file; **it is not encrypted**); removal from file-system snapshots or backups of your folder; a secure wipe of the disk. Nothing in this
feature leaves the computer.

## Who may read it

* **You**, through the routes below.
* **A model**, only through a model address you authorized for the new category **`memory`** (`POST /api/model-egress`, `categories: ["memory"]`). A configured address receives
  nothing. `ContextService.memory_lines()` returns the lines for a prompt: a header ("recorded behaviour, not verified, not a complete history; use only as a hint"), then one line per
  item with its recording date, source, source version and recorder, and for each category whether its coverage is complete. Nothing in the answer path calls it yet (see below).
* **A connected agent**, only if it holds the new `memory.read` permission (never a default; given on the Agents screen) **and** you chose, for that agent, which categories it may read
  (`PUT /api/local-agents/{agent_id}/memory`). Both are required: the permission alone reads nothing. The choice is held in memory only: it ends with the app, with the agent being
  disconnected, with any change of its permissions, and a category you turn off reads as empty. The gateway capability is `memory.relations.read` (inputs `query`, `limit`); each item
  carries its provenance and each answer its `exact`/`complete`/`gaps`. The agent cannot change anything.
* **The follow-up workflow**, as a cited factor. `POST /api/workflows/followup/propose` adds a top-level `memory` object when at least one category is on:
  `{factors: [{kind, text, recorded_at, provenance, expires_at, exact, complete, gaps}], complete, statement, semantic_verification}`. A factor reads "Shaped by your past choice:
  followup.payment_terms = "net 45", recorded on 2026-11-30." and is only about entries that shaped *this* proposal (`context.applied`) and workflows that ran. It is outside
  `proposals`, so a proposal's digest never depends on memory.

## Routes

Every route needs the person's own session; every route that changes or computes something is `human_only` (`agentic_os/projects/context_policies.py`); an agent has none of them.
Errors are `{"detail": {"error": code, "detail": words}}`: 422 refused input, 409 `category_off` or stale, 404, and **503 `unavailable`** when the graph store is not in this installation.

| Route | Purpose |
|---|---|
| `GET /api/memory/relations/state` | `{available, reason, default: "off", kinds: {kind: {authority, authority_words, deletion_words, default_retention_days, max_retention_days, categories}}, categories: [{category, kind, authority, words, enabled, retention_days, default_retention_days, deletion: "purge", data_use: {learning, restricted_sources}, edges, disabled_edges, nodes, relation_types}], location, storage_note, guarantees, not_guaranteed, restricted_providers, semantic_verification, leaves_this_computer: false}` |
| `POST /api/memory/relations/categories/{category}/enabled` | `{enabled, retention_days?, confirm_delete?}`. On: starts recording. Off: deletes the category (needs `confirm_delete: true` if it holds anything) and returns `{edges_removed, remnants, verified}` |
| `POST /api/memory/relations/categories/{category}/retention` | `{retention_days}` (1 to 3650); returns `removed_by_new_retention` |
| `POST /api/memory/relations/categories/{category}/data-use` | `{learning?, restricted_sources?}`, each `excluded` or `allowed` |
| `GET /api/memory/relations/{category}/items?relation_type=&source_id=&status=&q=&recorded_from=&recorded_to=&limit=&offset=` | list/search, newest first, at most 500 per page: `{total, shown, items: [{id, relation_type, src, dst, src_label, dst_label, status, imported_from, recorded_at, expires_at, confidence, provenance, data_use}]}` |
| `GET /api/memory/relations/{category}/items/{edge_id}` | explain one item: the item plus its source's coverage, `exact`, `complete`, `gaps`, `statement` |
| `POST /api/memory/relations/query` | `{category?, seeds[1..20], relation_types?, direction?, max_depth?, max_nodes?, timeout_ms?, explain?}`: a bounded traversal of one category (or every category that is on); named, parameterised, read-only: no query language. Returns per category `{hits, edges, exact, complete, truncated, truncation_reasons, gaps, clamped, effective, snapshot_id, statement, semantic_verification}` and the AND of `exact` and `complete` across categories |
| `POST /api/memory/relations/{category}/delete` | exactly one of `{edge_id}`, `{source_id}`, `{recorded_from?, recorded_to?}` (UTC instants), `{everything: true, confirm: "delete my <category> memory"}`; returns `{edges_removed, nodes_removed, remnants, verified}` |
| `POST /api/memory/relations/runtime_learning/items/{edge_id}/promote` | `{to, reason, confirm: true, entry}`: the only way an observation becomes your own entry (`constraint` or `preference`); `grant` and `fact` are refused with 422 `promotion_refused` |
| `GET /api/memory/relations/{category}/export` | `{schema: "aos.relationship-memory-pack/v1", category, manifest (aos.graph-pack/v1), nodes, edges}` |
| `POST /api/memory/relations/{category}/import/review` | `{pack}` to counts, relation types, refused items, `arrive_as: "disabled"`; writes nothing |
| `POST /api/memory/relations/{category}/import/apply` | `{pack}` to `{imported_edges, edge_ids, arrived_as: "disabled"}` |
| `POST /api/memory/relations/{category}/activate` | `{ids, reason}`: the only way an imported item becomes visible |
| `GET`/`PUT /api/local-agents/{agent_id}/memory` | which categories this agent may read (`PUT {categories: [...]}`; 422 if it lacks `memory.read`) |

## Consent, provider terms and authority

* **What worked before confers no authority.** An applied or answered follow-up, a learned note, a past choice: none of it is ever read by a standing authorizer, a consent check, provider-policy
  enforcement, an approval path or the permissions plane. Every item carries `confers_authority: false`; it may be shown only as a labelled hint or a cited past choice. A test lists every module
  that imports the memory package (the mounting modules only, none under `integration/`, `governance/`, `mission/` or `agent_gateway/`) and checks the package imports none of those.
* **Consent revocation propagates.** An item derived from an interaction with a person carries the interaction in its source id: a digest of the tenant and the subject (as the consent store spells it)
  plus the channel and purpose, never the subject. `RelationshipMemory.consent_revoked(tenant, subject, channel="*", purpose="*", source=...)` deletes every item derived from those interactions in
  every category (a `*` covers all channels or purposes, as a suppression does), with the learned notes that cited them, scans the files, and audits who and what (digest, channel, purpose, counts).
  Whoever holds the consent store calls it when a `ConsentRecord` is revoked; memory never imports or reads the consent store back. It deletes rather than disables: the retention rule for a
  revoked interaction is "do not keep". With a `consent_check` callable, nothing is recorded from an interaction whose consent does not stand (`consent_not_granted`).
* **Not wired yet:** the consent store (I-3) does not call `consent_revoked`, and no follow-up step supplies `interaction`. The seams and the behaviour are tested here; the call belongs to the integration work.
* **Provider data-use restrictions** (the `ProviderPolicy` classes of I-1) are described above: restricted-provider data is out of learning and embeddings by default and carries the provider's retention limit.

## Independence from Your context, and from business workflows

Relationship memory is optional and Your context never depends on it. Off, unavailable (the graph package absent) or removed (the package not in the build): saving, editing, exporting and
removing context, defining and applying follow-ups, registering and removing folders and connecting agents behave exactly as they do without the feature, and `POST /api/context/remove-all` answers
`{"removed": n}` unchanged. Nothing in `agentic_os/user_context/*`, `sidekick/followup.py`, `model_egress.py`, `desktop_sources.py` or `local_agents.py` imports the memory package; `context_api`
imports it inside a `try`/`except ImportError`. Any failure inside memory (recording, citing, erasing) is swallowed where it would touch a workflow: applying a follow-up step never waits for, or fails
because of, memory. `tests/test_user_context_independence.py` runs the same flows in all three states; the existing `tests/test_user_context_*.py` pass unchanged.

**Business identities** are resolved and persisted by the identity contracts (workstream I-2), not here. Memory may reference one by its opaque id (`identity/<id>`, edge `x-agentic-os.concerns`, given
as `identity_refs` on an applied step) and never resolves, stores or interprets it. No follow-up step supplies `identity_refs` yet.

## Acceptance checks for the screen

A later screen (in the UI repository, not built here) drives the routes above. It is done when each of these holds, and the tests named already pin them at the API:

1. Nothing is on at first, the screen says so, and saving context while off creates no file (`test_the_state_is_off_by_default_and_saving_context_records_nothing`).
2. Turning a category on shows its words, its retention (editable) and "from now on"; turning it off shows how many items will be deleted and needs the confirmation.
3. Every item shows its source, its recorder, its recording date and its expiry; "why is this here" opens the explain route (`..._can_be_explained`).
4. A result that is `exact` but not `complete` is never shown as complete, and the `gaps` and the `statement` are shown (`test_a_small_exact_traversal_over_an_incompletely_extracted_graph_is_not_complete`); nothing says "verified".
5. Delete by item, source, range and category shows `verified` and any `remnants` (`test_delete_by_item_source_range_and_everything_with_a_verified_remnants_check`).
6. "Remove all my context" also reports the memory it removed (`test_remove_everything_in_your_context_removes_the_relationship_memory_too_verified`).
7. An imported pack is reviewed, arrives switched off, and each item is switched on with a reason (`test_export_review_and_import_over_http_...`).
8. The agent screen offers the categories only for an agent that holds `memory.read`, and says that the choice ends with the app (`test_an_agent_reads_nothing_by_default_...`).
9. When `available` is false the screen says why and offers nothing else (`tests/test_relationship_memory_unavailable.py`).
10. Each item and each category shows its kind and authority; a learned item is labelled a hint everywhere, never beside "your choices" without the label, and its only action toward authority is
    "make this my own rule", which asks for a reason and writes an entry you author (`test_promoting_an_observation_over_http_...`).

## What is tested with what

Everything in `tests/test_relationship_memory_*.py` runs against the real SQLite graph provider of runtime-contracts on a real temporary directory (skipped, with the reason, where that
package is not installed), except: the contents of **session-document graphs are fixtures** (no extractor writes into one yet; the store, the lifecycle and the revocation hook are real);
**model egress is a decision stub** in the core tests and the real egress object with a loopback address and no network call in the API test; the **`memory.read` gateway path** is exercised
through the real local gateway with test agents. Not exercised: a real model, a real desktop build with the graph package frozen into it (the shipped build does not contain it), crash and
power-loss behaviour of the store (a provider property, qualified in runtime-contracts), large graphs, and the Windows file-permission path for the graph directory (it uses the provider's
POSIX `0700`/`0600`; the private-directory helper of the context store is used for the parent).

## Design notes for review

* The graph port can write, traverse, explain, export, import, expire and drop; it cannot list, delete one edge or a range, or change retention. `relationships/provider.py` adds those
  four on top of the SQLite provider's own connections and documented tables, and refuses to load (the feature is "unavailable") if the provider's internals are not as expected. They
  belong in the contracts (backlog).
* The provider expires an edge when either endpoint node has expired, and nodes are recorded once. A node shared by several sources (you, a workflow, an application) would take newer edges
  with it, so recording moves the recording time of the nodes it uses forward (`touch_nodes`); an edge's own time is never moved. After expiry, nodes no edge refers to are removed.
* A category is a scope, so retention is per category; the contract forbids opening a scope with a different retention, so a retention change rewrites the store's setting.
* `complete` is the contract's, unchanged: one partially extracted source anywhere in the category makes it false. This is strict on purpose.

## Not in this release

Per-node or per-edge permissions, sharing memory between people or devices, permission-aware retrieval, cross-host revocation (all Enterprise); encryption at rest; a screen; an extractor that
fills session-document graphs; recording from other workflows than the follow-up workflow; wiring memory lines into Sidekick's model prompts; a `tombstone` retention (only `purge` is offered).
