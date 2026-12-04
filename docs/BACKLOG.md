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
