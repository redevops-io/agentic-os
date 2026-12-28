# Launcher browser and axe evidence for the Apps screen (2026-11-29)

Purpose: record what was run for PR #722, and the CI coverage gap it exposed. Run on the merged tree `521e2b54` (the PR branch after merging `release/0.6.0` at `f782feda`).

| Item | Value |
|---|---|
| Command | `RDO_BROWSER_TESTS=1 RDO_AXE_JS=<axe.min.js> pytest tests/test_launcher_page_browser.py -v`, under `env -i` with a throwaway HOME and TMPDIR |
| Playwright | 1.55.0, Chromium 1187 (cached build) |
| axe-core 4.10.3 (the version the acceptance workflows install) | 106 passed, 109.6 s |
| axe-core 4.11.3 | 106 passed, 109.1 s |
| New cases | the `apps` axe state at 560x640 and 320x640, light and dark: 4 per axe version, all passed |

The test reads whichever `axe.min.js` it is given and does not enforce a version. An earlier docstring said "4.10.x"; it now states the versions that were run.

## CI coverage gap

`tests/test_launcher_page_browser.py` is skipped in every CI workflow: none sets `RDO_BROWSER_TESTS` or `RDO_AXE_JS`. `desktop-candidate-acceptance.yml` and `published-artifacts-acceptance.yml` install axe-core 4.10.3 for a different runner (Node/Playwright, `packaging/acceptance/ui_workflow.mjs`). So the launcher page's CSP, keyboard and axe checks in this module have no CI gate; the evidence above is a local run. Closing the gap (a CI job that installs Playwright and axe-core 4.10.3 and sets the two variables) is a separate change and is not part of this PR.

Raw logs and checksums: `~/qualification/launcher-axe-evidence/` (`pytest-axe-4.10.3.log`, `pytest-axe-4.11.3.log`, `tested-commit.txt`, `SHA256SUMS`), copied to `/Volumes/backup/launcher-axe-evidence-20261129/`.
