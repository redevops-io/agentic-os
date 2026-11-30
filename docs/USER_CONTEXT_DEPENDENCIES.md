# Dependency review: user context, local documents, model endpoints

Scope: what this release adds to the shipped desktop and what it deliberately does not. Date: 2026-11-30.

## Added to the shipped desktop

| Component | Licence | Why | Pin | Notes |
|---|---|---|---|---|
| `pypdf` 6.19.0 | BSD-3-Clause | text of PDFs a person registers | `pyproject.toml` extra `documents`; `packaging/requirements.in`; hashes in `packaging/locks/requirements-{macos,windows,linux}.lock` and `packaging/requirements.lock`; recorded as the one documented ADDITION in `packaging/verify-pins.py` (`pins consistent`) | Pure Python, no dependencies on Python 3.12, so no native wheel per OS. The version is what the locks' dated bound resolves (2026-09-18); newer releases exist and moving the bound is a separate, whole-build pin refresh. Licence text comes from the wheel's own `LICENSE` at notice-generation time |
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
  input size cap, and CPU and address-space limits where the OS honours them (POSIX; macOS ignores the address-space limit and Windows relies on the wall-clock
  kill). A bad file costs one skipped file with a reason, never the app.
* **The frozen path is not yet verified.** The child is the same sidecar binary re-run with `extract-text`; it was tested as a script, not yet in a frozen
  one-file build, where each re-exec unpacks the bundle and may be slow. The build qualification must exercise it on all three OSes (acceptance XP-1).
* **pypdf 6.19.0 is not the newest release.** Its fixes since are not applied until the pin bound moves.
* The three lock files were regenerated for macOS arm64, Windows x64 and Linux x64 from one machine by `uv pip compile --python-platform`; they were not
  installed on Windows or Linux in this change.
