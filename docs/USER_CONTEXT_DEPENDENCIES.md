# Dependency review: user context, local documents, model endpoints

Scope: what this release adds to the shipped desktop and what it deliberately does not. Date: 2026-11-30.

## Added to the shipped desktop

| Component | Licence | Why | Pin | Notes |
|---|---|---|---|---|
| `pypdf` 7.2.0 | BSD-3-Clause | text of PDFs a person registers | `pyproject.toml` extra `documents`; `packaging/requirements.in`; hashes in `packaging/locks/requirements-{macos,windows,linux}.lock` and `packaging/requirements.lock`; recorded as the one documented ADDITION in `packaging/verify-pins.py` (`pins consistent`) | Pure Python, no dependencies on Python 3.12, so no native wheel per OS. The version is resolved with its OWN cut-off (`LOCK_EXCLUDE_NEWER_PYPDF` in `packaging/toolchain.env`, constraint `pypdf>=7.2.0` in `packaging/lock-constraints.in`, decision pins-17 in `packaging/PINS.md`); every other package keeps the 2026-09-18 bound. 7.2.0 was released 2026-11-26: no published advisory affects it, while 32 affected the 6.19.0 first pinned and 14 still affect the last 6.x (6.21.4). Licence text comes from the wheel's own `LICENSE` at notice-generation time |
| SQLite FTS5 | public domain | full-text index | none: it is the SQLite already inside CPython | The macOS sidecar's `_sqlite3` module was inspected (FTS5 is compiled in). Windows and Linux are NOT yet verified: the store detects FTS5 at start and otherwise runs the same API on a pure-Python BM25, covered by the same tests, so a missing FTS5 degrades speed, not correctness |
| stdlib `zipfile` + `xml.parsers.expat` | PSF | DOCX text | none | Chosen over `python-docx` + `lxml` (MIT + BSD-3, a native extension on every OS and architecture). Expat is used directly so DOCTYPE and entity declarations are rejected before any entity exists |

No new network dependency, no model, no downloaded code at run time.

## Considered and not used

| Candidate | Reason |
|---|---|
| `redevops-rag` (AGPL-3.0, pulls `sentence-transformers` and torch) | the desktop sidecar's spec lists it, `sentence_transformers` and `torch` in `excludes`; the desktop provides a lighter store of the same `RagStore` shape, so either can be injected. `tests/test_user_context_edition.py` pins the exclusion |
| `context-runtime` (AGPL-3.0 + Commons Clause) | external and optional only, through the existing `ContextRuntime` protocol (`agentic_os/mission/context.py`). Not bundled; the licence question for bundling is open |
| DuckDB full-text extension | downloads an extension at run time |
| `python-docx` + `lxml` | see above |
| `pdfminer.six` (MIT) | pure Python but slower and needs `charset-normalizer`; no advantage over pypdf here |
| PyMuPDF (AGPL or commercial) | large native binaries on every OS; licence complexity for a Store listing |
| OCR for scanned PDFs, embeddings, any local model | not in this release; a scanned PDF is reported "no text layer" |

## Risks that remain, and what bounds them

* **PDF parsers are a recurring source of denial-of-service defects.** Extraction of PDF and DOCX runs in a child process with a wall-clock kill (20 s), an
  input size cap, and a memory cap on every OS (`Limits.max_child_memory_bytes`, 1 GiB): Linux sets `RLIMIT_AS` (twice the cap, as address space) and CPU limits in the child;
  macOS, which ignores `RLIMIT_AS`, has the parent poll the resident memory of the child's process group every 0.1 s (`ps`) and kill it above the cap; Windows puts the child in a
  Job Object with a per-process memory limit (a quarter above the cap) and polls its commit (`agentic_os/knowledge/child_memory.py`). A child stopped for time or memory is skipped
  as `limit_exceeded` and counted. A bad file costs one skipped file with a reason, never the app. The memory cap is approximate by one polling interval (measured peaks 1.0 to 1.6 GiB
  against the 1 GiB cap on macOS for inputs that allocate about 2 GB/s; on Linux the same input stays below the 2 GiB address-space limit and is read to the end at 1.7 GiB resident),
  and pure slowness is bounded only by the 20 s clock: the pypdf maintainers do not treat it as a vulnerability.
* **The kill budget cannot be restarted by asking again** (`agentic_os/knowledge/extraction_guard.py`, XP-1). The per-scan budget (3 killed children, `StoreLimits.max_child_kills`) is only
  the first layer: every child is admitted by one object per process that holds (a) at most 2 children at a time across all registrations, (b) a rolling ledger of killed children (6 within
  10 minutes, across all registrations) after which no PDF or DOCX child is started, (c) a memory of files that killed a child by path, size and modification time and by SHA-256 of the content (so a
  renamed copy is known too), kept until the file changes, and the scan itself is single-flight: an identical request while one runs or waits joins it. Guarantees, per process lifetime and
  nothing more: children running at once <= 2; children killed in any 10-minute window <= 6 + 2 - 1 (children already running when the ledger filled may still be killed and counted); a
  known file costs one child until it changes; the report names every skipped document with its reason and, for refusals, one of `run_kill_budget`, `process_kill_budget`, `known_killer`, `busy`. Not
  guaranteed: anything across a restart (the state is in memory by design: a restart tries a hostile file once more), or across two sidecar processes (a second process has its own state), or a
  cost for the files that stop at the first kill (a 20 s clock each, two at a time). A side effect to know: while the ledger is full an ordinary PDF is refused too (plain text is not), for up to 10 minutes.
* **Where each of these is verified.** In the repository's tests on every push (`tests/test_extraction_guard.py`: 20 concurrent registrations of a hostile folder, repeats, the ledger window, the
  known-killer memory, orphans; `tests/test_knowledge_hostile_inputs.py`: the six hostile PDFs against the locked pypdf 7.2.0, deterministic, with a test that fails if another version is installed) with
  fake workers and real pypdf in a child. In the acceptance of each installer (`packaging/acceptance/hostile_extraction.py`, run by `desktop-candidate-acceptance.yml` against the INSTALLED app on macOS,
  Windows and Linux): the same cases through the real HTTP API with the measured peak memory of the child tree, wall time, orphans, responsiveness, the 3-kill budget, the ledger and 20 concurrent
  registrations. Run on a source checkout on macOS arm64 and in a Linux arm64 container on 2026-11-30 (62 of 62 checks each); NOT yet run on Windows or on a frozen build (see below).
* **The Windows memory path has not been run.** The Job Object and `GetProcessMemoryInfo` code is guarded (every call is best effort, a failure leaves the 20 s clock and, if only
  the job failed, the polling) and its structure sizes are tested on every OS, but the first run on Windows is the hostile-extraction acceptance (XP-1): it reads back whether the Job Object was active (`knowledge.extraction.last_child.job_active` in `/api/context/state`) and fails if it was not.
* **The frozen path is not yet verified.** The child is the same sidecar binary re-run with `extract-text`; it was tested as a script, not yet in a frozen
  one-file build, where each re-exec unpacks the bundle and may be slow. `hostile_extraction.py` exercises it on all three OSes against the installed candidate and sizes its short clock from the time an ordinary document took, so a slow unpack is measured, not guessed.
* **pypdf 7.2.0 is four days old** (released 2026-11-26; the repository's rule for certifi was "about two weeks"). Chosen on purpose (pins-17): every published advisory affects older
  versions (32 for 6.19.0, 14 of them also for 6.21.4), and about 110 hostile inputs of the 2026-11-30 review behaved identically on 6.21.4 and 7.2.0. The fallback is 6.21.4
  (`lock-constraints.in` would become `pypdf>=6.21.4`). Scanners lag: OSV and PyPI listed 18 of the 32 advisories for 6.19.0 and none of the 14 fixed only in 7.x at the time.
  7.x skips some inputs 6.x read (more than 16 chained filters, a content stream above its token limit) and reports `no_text_layer` where 6.x said `malformed` for some broken inline images; both are skips.
* The three lock files were regenerated for macOS arm64, Windows x64 and Linux x64 from one machine by `uv pip compile --python-platform`; they were not
  installed on Windows or Linux in this change.
