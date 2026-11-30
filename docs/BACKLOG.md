# Backlog (accepted limitations and follow-ups)

Items the release qualification found and the owner accepted as documented limitations of the desktop's user-context features. Each is described to users in `docs/USER_CONTEXT.md`.

| Item | Today | Why deferred | Notes |
|---|---|---|---|
| Project-level scope for limits, minimums and preferences | A limit applies to a whole application; to differ for one project, define a workflow whose trigger names the project. The screens say so. | needs applications to declare a project key; a design decision | `GET /api/context/declarations` already returns `unsupported` |
| Application-specific terminology | A term applies everywhere or to one workflow; one saved for an application is refused (a free-text question has no application). | Sidekick does not know the application a question is about | revisit when questions carry an application context |
| OCR | Scanned PDFs are skipped and counted with the reason. | no OCR dependency is shipped | candidate: optional local OCR extra |
| XLSX | Spreadsheets are not read as documents (reported as an unsupported type); CSV is read. | a hardened, isolated reader is needed | candidate: stdlib OOXML reader like the DOCX one |
| Aggregation | Totals, counts and conversions are never calculated for the person and a model's computed figure is withheld. | verification of derived figures is a different feature | answer from the application's record; candidate: deterministic aggregation over registered CSV with shown rows |
| Retrieval coverage | Search is word-based; the qualification found the evidence among the quoted passages for 90% of questions that have a key. | semantic retrieval pulls in heavy dependencies | candidate: query expansion, passage windows |
| Model reading accuracy | A model's reading of legal/medical passages was wrong in 37% of accepted answers in the qualification sample; always labelled unverified. | general reasoning is out of scope | no claim of accuracy; labels and documentation only |
| Follow-up list length | At most 20 proposals are listed; the total is shown. | UI paging | add paging |
| Models without a thinking switch | A model that spends its budget thinking and rejects the thinking-off field falls back to quoted passages with the reason. | per-server behaviour | optional per-address setting |
| Graph port: list, selective delete, change retention | `relationships/provider.py` adds `list_edges`, `delete_edges`, `set_retention`, `touch_nodes`, `purge_orphans` and a remnants scan on top of the SQLite provider's internals | the port (runtime-contracts #47/#48) has none of them | upstream them (and node recording-time refresh) into `aos.graph/v1`, then delete the subclass |
| Relationship memory screen | The routes and acceptance checks exist (`docs/USER_RELATIONSHIP_MEMORY.md`); no screen | the UI is a separate repository | drive the routes; pass the nine acceptance checks |
| Memory in Sidekick's prompts | `ContextService.memory_lines()` exists and is egress-gated; no answer path calls it | needs a decision on what a prompt should carry | wire after the screen; keep the `memory` egress category |
| Session-document graph extractor | `knowledge/session_graphs.py` is the store, lifecycle and revocation hook; nothing fills it | needs the extractor of redevops-rag and its coverage records | fill it from the indexer; completeness comes from coverage |
| Graph package in the desktop build | Not pinned or frozen into 0.1.8; the feature reports unavailable | contracts #47/#48 are unreleased; frozen-build qualification (size, PyInstaller, signing) is separate | pin a released runtime-contracts, qualify the frozen build on every platform |
| Recording from other workflows and a `tombstone` retention | Only the follow-up workflow, Your context and the runtime-learning API record; deletion is always `purge` | scope of the slice | add recorders as workflows declare what they honour |
| Relationship memory at rest | Not encrypted; folder permissions only | same as the context file | optional OS-keystore encryption |
| Provider policy table in the app | `RelationshipMemory(policies=, app_provider=)` read ProviderPolicy (I-1) terms; the app passes neither, so applications count as their own provider and no limit applies | the policy table and the application-to-provider/binding map belong to the integration work (I-1, I-2) | wire both; the tests already pin the behaviour |
| Evidence-backed relationships producer | `record_evidence_relationship` exists and checks authorization; nothing calls it | needs the extractor and its coverage records | call it from the session-graph extractor, with the registration's live check |
| Business identity references | `identity_refs` on an applied step creates `x-agentic-os.concerns` edges to opaque ids; no step supplies them | identity resolution is persisted by I-2 | pass the ids the identity contracts give a record |
