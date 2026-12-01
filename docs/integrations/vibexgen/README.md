# VibeXGen integration: Phase 0 (planning and measurements), 2026-12-01

Purpose: take VibeXGen from a standalone app to a native, cross-app part of the rAIls Apps desktop. This folder holds the plan, the measured dependency and packaging facts and the licensing decision register. It is documentation only: no release file, pin, signing script, workflow or version was changed, and nothing was published.

| File | Content |
|---|---|
| [PLAN.md](PLAN.md) | architecture (one core, two front doors, one binary), the asset contract, how Sidekick drives editing, how W3 is mounted, the release-line files that would change, work packages, qualification gates, risks, owner decisions |
| [DEPENDENCIES.md](DEPENDENCIES.md) | Python, UI, build, ffmpeg, font and model dependencies with licences and per-platform notes; what each addition puts in a signed installer; the pin mismatch |
| [LICENSING_REGISTER.md](LICENSING_REGISTER.md) | decisions L-01 to L-15: question, options, recommendation, evidence, who decides, what each blocks |
| [PACKAGING_COSTS.md](PACKAGING_COSTS.md) | measured sizes and startup (macOS arm64, Linux arm64), dmg deltas against the published 0.1.8 image, what could not be measured and what CI must record |

Related: `docs/integrations/W3.md` and `docs/integrations/VIBEXGEN_PACKAGING.md` on the integration branches (not yet on `main`). A reuse map that names private repositories and paths is kept privately and is not part of this folder.
