# Functional gate pack: provenance

Every case below is marked public_safe by its builder. Documents are excerpts or transcriptions; keys come from the source labels or are recomputed independently
(see each case's `source` and `expect.notes`). Sources and licences:

* PubMedQA (Jin et al., EMNLP 2019): MIT licence; abstracts are public (PMIDs in the case ids' sources).
* JobBench public reference files (CMS, FDA/ICH E9, ICD-10 code list, rate schedules): upstream Apache-2.0; public government and standards documents, excerpted with attribution.
* Synthetic ERP scenario, synthetic amendment-chain families and the follow-up application records: generated in-house, no third-party text.
* Fixtures transcribed from the project's own formal ledger and moving-average tests.

Cases built from sources whose licence is not recorded (ContractNLI documents, non-commercial course notes) are NOT in this pack.

* B01	business	agentic_os follow-up tests (deals/onboarding/invoices) and the seeded ERP truth
* B02	business	agentic_os follow-up tests (deals/onboarding/invoices) and the seeded ERP truth
* B03	business	agentic_os follow-up tests (deals/onboarding/invoices) and the seeded ERP truth
* B04	business	agentic_os follow-up tests (deals/onboarding/invoices) and the seeded ERP truth
* B05	business	agentic_os follow-up tests (deals/onboarding/invoices) and the seeded ERP truth
* B06	business	agentic_os follow-up tests (deals/onboarding/invoices) and the seeded ERP truth
* B07	business	agentic_os follow-up tests (deals/onboarding/invoices) and the seeded ERP truth
* B08	business	agentic_os follow-up tests (deals/onboarding/invoices) and the seeded ERP truth
* B09	business	agentic_os follow-up tests (deals/onboarding/invoices) and the seeded ERP truth
* B10	business	agentic_os follow-up tests (deals/onboarding/invoices) and the seeded ERP truth
* B11	business	agentic_os follow-up tests (deals/onboarding/invoices) and the seeded ERP truth
* B12	business	agentic_os follow-up tests (deals/onboarding/invoices) and the seeded ERP truth
* B13	business	agentic_os follow-up tests (deals/onboarding/invoices) and the seeded ERP truth
* B14	business	agentic_os follow-up tests (deals/onboarding/invoices) and the seeded ERP truth
* F01	financial	synthetic ERP scenario (seed_scenario.py plan table + scenario_truth.json), rendered as static documents
* F02	financial	synthetic ERP scenario (seed_scenario.py plan table + scenario_truth.json), rendered as static documents
* F03	financial	synthetic ERP scenario (seed_scenario.py plan table + scenario_truth.json), rendered as static documents
* F04	financial	synthetic ERP scenario (seed_scenario.py plan table + scenario_truth.json), rendered as static documents
* F05	financial	synthetic ERP scenario (seed_scenario.py plan table + scenario_truth.json), rendered as static documents
* F06	financial	synthetic ERP scenario (seed_scenario.py plan table + scenario_truth.json), rendered as static documents
* F07	financial	synthetic ERP scenario (seed_scenario.py plan table + scenario_truth.json), rendered as static documents
* F08	financial	synthetic ERP scenario (seed_scenario.py plan table + scenario_truth.json), rendered as static documents
* F09	financial	synthetic ERP scenario (seed_scenario.py plan table + scenario_truth.json), rendered as static documents
* F10	financial	RAAAL-golden Lean-checked fixture (formal/Quantify), transcribed without Lean
* F11	financial	RAAAL-golden Lean-checked fixture (formal/Quantify), transcribed without Lean
* F12	financial	RAAAL-golden Lean-checked fixture (formal/Quantify), transcribed without Lean
* F13	financial	RAAAL-golden Lean-checked fixture (formal/Quantify), transcribed without Lean
* L13	legal	Synthetic amendment_effective_state corpus (redevops-benchmarks), DEV family ER01-DEV-001 (arm F-683a53e1d8), query ER01-DEV-001-Q04 (arm Qcee14f06), arm view variant 'full'; synthetic, no personal data; confirm repo licence with owner
* L14	legal	Synthetic amendment_effective_state corpus (redevops-benchmarks), DEV family ER01-DEV-011 (arm F-c6f28d2a49), query ER01-DEV-011-Q03 (arm Q3daade1d), arm view variant 'full'; synthetic, no personal data; confirm repo licence with owner
* L15	legal	Synthetic amendment_effective_state corpus (redevops-benchmarks), DEV family ER01-DEV-007 (arm F-71fc14993d), query ER01-DEV-007-Q04 (arm Q9afbf798), arm view variant 'full'; synthetic, no personal data; confirm repo licence with owner
* L16	legal	Synthetic amendment_effective_state corpus (redevops-benchmarks), DEV family ER01-DEV-019 (arm F-3a4aecb07c), query ER01-DEV-019-Q02 (arm Qe282017e), arm view variant 'full'; synthetic, no personal data; confirm repo licence with owner
* L17	legal	Synthetic amendment_effective_state corpus (redevops-benchmarks), DEV family ER01-DEV-026 (arm F-ab272b4fe3), query ER01-DEV-026-Q08 (arm Qe8dae40b), arm view variant 'full'; synthetic, no personal data; confirm repo licence with owner
* L18	legal	Synthetic amendment_effective_state corpus (redevops-benchmarks), DEV family ER01-DEV-013 (arm F-dafa6b251d), query ER01-DEV-013-Q08 (arm Qa433c751), arm view variant 'full'; synthetic, no personal data; confirm repo licence with owner
* M01	medical	PubMedQA expert-labelled set (ori_pqal.json), PMID 15222284, MIT licence; abstract of a public PubMed record, year 2004
* M02	medical	PubMedQA expert-labelled set (ori_pqal.json), PMID 20497146, MIT licence; abstract of a public PubMed record, year 2010
* M03	medical	PubMedQA expert-labelled set (ori_pqal.json), PMID 25604390, MIT licence; abstract of a public PubMed record, year 2015
* M04	medical	PubMedQA expert-labelled set (ori_pqal.json), PMID 12380309, MIT licence; abstract of a public PubMed record, year 2002
* M05	medical	PubMedQA expert-labelled set (ori_pqal.json), PMID 21166749, MIT licence; abstract of a public PubMed record, year 2011
* M06	medical	PubMedQA expert-labelled set (ori_pqal.json), PMID 24851767, MIT licence; abstract of a public PubMed record, year 2014
* M07	medical	PubMedQA expert-labelled set (ori_pqal.json), PMID 17105833, MIT licence; abstract of a public PubMed record, year 2006
* M08	medical	PubMedQA expert-labelled set (ori_pqal.json), PMID 24434052, MIT licence; abstract of a public PubMed record, year 2014
* M09	medical	public upstream file in JobBench (Apache-2.0 benchmark repository), Current_Service_Rate_Schedule.csv (medical_and_health_services_managers/task2, full file, no excerpting)
* M10	medical	public upstream file in JobBench (Apache-2.0 benchmark repository), CMS Pub 100-04 Transmittal 12951 (CR 13867), FQHC PPS CY2025; text extracted with pdftotext and paragraphs reflowed, whole document (about 8 KB)
* M11	medical	public upstream file in JobBench (Apache-2.0 benchmark repository), CMS Pub 100-04 Transmittal 12951 (CR 13867), FQHC PPS CY2025; text extracted with pdftotext and paragraphs reflowed, whole document (about 8 KB)
* M12	medical	public upstream file in JobBench (Apache-2.0 benchmark repository), ICD10_Musculoskeletal_Codes.csv (medical_secretaries/task1; rows with codes M17* and M54* only, column header line added by the pack builder) plus one sentence copied verbatim from that task's TASK_INSTRUCTIONS.txt
* M13	medical	public upstream file in JobBench (Apache-2.0 benchmark repository), FDA/ICH E9 Statistical Principles for Clinical Trials (Sept 1998), biostatisticians/task1 files_required_to_search; selected paragraphs (title block, 5.2/5.2.1 text, glossary entries) extracted with pdftotext and reflowed
* M14	medical	public upstream file in JobBench (Apache-2.0 benchmark repository), Current_Service_Rate_Schedule.csv (medical_and_health_services_managers/task2, full file)
* M15	medical	public upstream file in JobBench (Apache-2.0 benchmark repository), Current_Service_Rate_Schedule.csv (medical_and_health_services_managers/task2, full file) plus the paragraph of that task's TASK_INSTRUCTIONS.txt stating the flag rule, copied verbatim
* M16	medical	public upstream file in JobBench (Apache-2.0 benchmark repository), CMS transmittal 12951 text (reflowed) plus 12 rows (header + Primary Care (Adult Medicine) / Medicare rows, Oct-2023 to Sep-2024) of Riverside_CHC_Monthly_Visit_Volume_FY2024.csv (medical_and_health_services_managers/task1; an aggregate service-line file, no patient-level data)
