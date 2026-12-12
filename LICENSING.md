# Licensing of the Agentic Apps artifacts

This file is the single place that states which licence statement the shipped
artifacts carry, which files hold the texts, and what the statement does and
does not cover. It restates what the existing licence files already say. It
does not choose legal terms, it is not legal advice, and nothing in it says
that any component or distribution is cleared. Points that need the owner or
counsel are marked `[OWNER DECISION D-LIC-n]` and are listed, with what ships
meanwhile, in [packaging/DECISIONS-REQUIRED.md](packaging/DECISIONS-REQUIRED.md).

## 1. The statement

<!-- licence-statement:begin -->
The ReDevOps core platform (the agentic-os control plane, sidecar, launcher, Projects UI and the Agentic Apps desktop distribution that contains them) is source-available (family licence: AGPL-3.0-or-later with the Commons Clause).

SPDX-License-Identifier: LicenseRef-AGPL-3.0-or-later-with-Commons-Clause
<!-- licence-statement:end -->

No registered SPDX identifier exists for this combination: the Commons Clause
is a licence condition, not an SPDX exception, so a `LicenseRef-` name is used
(see [LICENSE.md](LICENSE.md)). Tooling that expects a registered identifier
reports the project as unrecognised.

Copyright line, as written in [LICENSE.md](LICENSE.md): "Copyright (c) 2025-2026 RedevOps."

### The three licence categories

| Category | Licence | Where the text is |
|---|---|---|
| 1. ReDevOps core platform: the agentic-os core, control plane, sidecar, launcher, Projects UI, and other ReDevOps platform components, except where a component states otherwise | GNU AGPL-3.0-or-later with the Commons Clause (source-available; not OSI-approved open source, because the Commons Clause adds a commercial restriction) | [LICENSE](LICENSE), [LICENSE-COMMONS-CLAUSE](LICENSE-COMMONS-CLAUSE), [LICENSE.md](LICENSE.md) |
| 2. The 21 applications under `apps/` | GNU AGPL-3.0-only, without the Commons Clause and without other commercial restrictions (`SPDX-License-Identifier: AGPL-3.0-only`) | `apps/<name>/LICENSE` (the GNU AGPL version 3 text) and [apps/README.md](apps/README.md) |
| 3. Bundled third-party components | Their own licences. These terms do not replace or override them; their texts, copyright notices and attributions are preserved in `THIRD_PARTY_NOTICES.txt` and the source-distribution obligations they carry remain | `THIRD_PARTY_NOTICES.txt`, `NOTICES_MISSING.md` |

Public documents describe the core and the desktop distribution as source-available and never as an unrestricted open-source product.
How the AGPL-3.0-only applications relate to the Commons-Clause core they depend on is under legal review (`[OWNER DECISION D-LIC-3]`, section 6);
until that review is finished no document states that the applications are cleared to be combined with the core.

`[OWNER DECISION D-LIC-1]` The three-category wording of section 1 follows the owner's licensing decision of 2026-11-10 (core: AGPL-3.0-or-later
with the Commons Clause; applications: AGPL-3.0-only; third-party: original licences). The gate entry stays OPEN until the owner's signed decision
record exists (`docs/legal/OWNER_DECISION_FORM.md`); this paragraph is not that record.

### Schedule of components

Which part of this repository, and of what the artifacts contain, falls into which category. The path-by-path inventory is
[docs/legal/COMPONENT_LICENCE_INVENTORY.md](docs/legal/COMPONENT_LICENCE_INVENTORY.md) (generated, and tested so that every tracked
file belongs to exactly one row). This schedule states the owner's intent; it does not decide any legal question.

**Schedule A: the ReDevOps core platform (category 1: AGPL-3.0-or-later with the Commons Clause).** The "Software" of
[LICENSE-COMMONS-CLAUSE](LICENSE-COMMONS-CLAUSE) is understood to mean these components (see "Scope of the Commons Clause condition" in
[LICENSE.md](LICENSE.md)):

| # | Component | Where |
|---|---|---|
| A1 | the agentic-os control plane and Projects API (Python package `agentic_os`) | `agentic_os/` |
| A2 | the sidecar `redevops-sidecar` that freezes A1 | `packaging/sidecar_main.py`, `packaging/redevops-sidecar.spec`, `packaging/stage-sidecar.sh` |
| A3 | the launcher `redevops-launcher` (Tauri shell) and the desktop shell of the main line | `deploy/launcher/`, `deploy/desktop-shell-main/` |
| A4 | the Projects UI as shipped in the sidecar (built from the separate `redevops-projects` repository; `[OWNER DECISION D-LIC-2]`: that repository's own statement was not re-read for this schedule) | `agentic_os/projects_ui` (fetched at build from `packaging/ui-artifacts/`, pinned by `packaging/projects_ui.lock.json`) |
| A5 | the desktop distribution built from A1 to A4 (macOS `.dmg`, Windows `.msi` and NSIS `.exe`, Linux `.deb` and AppImage), and its notice and About files | build output of `packaging/` |
| A6 | the platform's packaging, notice, signing and gate tooling, scripts, deployment files, demo services, documentation, tests, conformance and audit material, CI workflows and the optional voice integration | `packaging/` (except the paths in B3), `scripts/`, `deploy/` (except `deploy/launcher/` and `deploy/desktop-shell-main/`, which are A3), `docs/` (except `docs/legal/sources/`), `tests/`, `integrations/`, `conformance/`, `audit/`, `examples/`, `snap/`, `.github/`, root files |

**Schedule B: excluded from the core, with the category they fall into.**

| # | What | Category and licence | Where |
|---|---|---|---|
| B1 | the 21 applications | category 2: GNU AGPL-3.0-only, without the Commons Clause | `apps/<name>/`, each with `apps/<name>/LICENSE` |
| B2 | third-party cores that the applications wrap, and everything inside the third-party Python wheels, Rust crates, CPython, OpenSSL, PyInstaller, Microsoft runtime files, installer stubs and JavaScript libraries that the artifacts contain | category 3: their own licences, unchanged | listed in `THIRD_PARTY_NOTICES.txt`, `NOTICES_MISSING.md`, `packaging/notices/components.json` |
| B3 | third-party texts kept verbatim in this repository | category 3: their own licences | `packaging/notices/texts/`, `docs/legal/sources/`, `packaging/ui-artifacts/` (the React, ReactDOM and scheduler part is MIT) |
| B4 | the standard licence texts | the FSF text of the GNU AGPL version 3 and the Commons Clause v1.0 text, unchanged | `LICENSE`, `LICENSE-COMMONS-CLAUSE` |

**Schedule C: separate repositories whose code the artifacts contain.** `runtime-contracts` (v0.3.20), `discovery-runtime` (v0.1.31), `context-runtime` (interim commit c72dc90a, main after #134, version 0.7.3, owner decision D-A2),
`redevops-connectors` (interim commit d6c7fb6d, main after #29, version 0.1.0) and `knowledge-frontier` (v0.2.1) are pinned in `packaging/git-pins.json`. Each declares its own licence in
its own repository (the inventory lists what each declares). The statement in section 1 is not a statement about them, and cannot supply a
licence file that a pinned tag lacks (`[OWNER DECISION D-LIC-2]`). The v0.1.1 and v0.2.1 tags are the earlier pinned tags plus licence files only (AGPL-3.0-or-later with the Commons Clause, as the owner stated for D-LIC-2); they exist in the workspace mirror and must be pushed to the public repositories before a binary is distributed. The `context-runtime` and `redevops-connectors` pins are interim commit pins (marked `unreleased` in `packaging/git-pins.json`; `RELEASE_PINS=1` refuses them): they move to release tags before any binary is distributed, and the D-LIC-2 licence statement is re-checked against those tags (the `redevops-connectors` main carries its own licence files, worded differently from v0.1.1's).

**Material that cannot be covered automatically.** Authorship by an AI agent (four commits), the mapping of three author identities to one
rightsholder, images and icons without an authorship record, and the wrapped third-party cores are listed as flags F1 to F9 in the inventory.
They are for the owner and counsel (D-LIC-2, D-LIC-8, D-LIC-11, N4); a statement in this file does not make them covered.

## 2. The texts

| File | What it is |
|---|---|
| [LICENSE](LICENSE) | the GNU Affero General Public License, version 3, 19 November 2007 (verbatim text) |
| [LICENSE-COMMONS-CLAUSE](LICENSE-COMMONS-CLAUSE) | the "Commons Clause" License Condition v1.0, naming `agentic-os` as the Software and RedevOps as the Licensor |
| [LICENSE.md](LICENSE.md) | the owner's statement of the combination, the effective date (2026-08-08) and the reasoning |
| this file | which artifact carries which statement (section 3) and the open points (section 5) |
| [docs/legal/COMPONENT_LICENCE_INVENTORY.md](docs/legal/COMPONENT_LICENCE_INVENTORY.md) | the path-by-path inventory behind the schedule above, with the flags |

The build configuration places the three licence files and this file in a
`Licenses` folder of each artifact, together with `THIRD_PARTY_NOTICES.txt`
(how, and what has been observed per artifact:
[packaging/notices/README.md](packaging/notices/README.md)).

## 3. What carries the statement

| Artifact or field | Value |
|---|---|
| `pyproject.toml`, `[project] license` | `LicenseRef-AGPL-3.0-or-later-with-Commons-Clause` (PEP 639 licence expression), with `license-files` naming the four files above |
| `deploy/launcher/src-tauri/Cargo.toml` | `license-file = "../../../LICENSING.md"`; no `license` SPDX field (a plain `AGPL-3.0-or-later` there would omit the Commons Clause) |
| `deploy/launcher/src-tauri/tauri.conf.json`, `bundle.resources` | delivers `Licenses/` into the macOS app bundle (`Contents/Resources/Licenses`) and into the Windows install directory |
| `deploy/launcher/src-tauri/tauri.conf.json`, `bundle.copyright` | the copyright line of section 1 |
| `README.md`, licence badge and "License" section | AGPL-3.0-or-later with the Commons Clause, source-available |
| `modules.yaml` header | AGPL-3.0-or-later with the Commons Clause, source-available |
| the sidecar's licensing answer (`agentic_os/stack_knowledge.py`, entry `licensing`) | the section 1 statement |

`packaging/notices/check_licence_statements.py` fails if any of these fields
stops agreeing with section 1.

## 4. What it covers, and what it does not

Covered by the statement in section 1 (first-party code in this repository, as
built into the artifacts):

* the `agentic_os` Python package (the control plane and Projects API), the
  sidecar `redevops-sidecar` that freezes it, and the Projects UI bundle
  served by the sidecar (vendored from the separate `redevops-projects`
  repository: `[OWNER DECISION D-LIC-2]` records that its licence statement was
  not re-read here);
* the `redevops-launcher` crate (the Tauri shell) and the installers that
  contain it: the macOS `.dmg`, the Windows `.msi` and the Windows NSIS `.exe`.

Not covered by it:

* third-party components (Python wheels, Rust crates, CPython, OpenSSL,
  Microsoft runtime files, JavaScript in the UI bundle). They remain under
  their own licences, whose texts are collected in `THIRD_PARTY_NOTICES.txt`;
  items for which no text could be found are listed in `NOTICES_MISSING.md`
  (same folder) and in the decision register;
* the sibling first-party packages that are imported (`runtime-contracts`,
  `redevops-connectors`, `knowledge-frontier`), each of which declares its own
  licence in its own repository; two of those declarations are marked there as
  inferred (`[OWNER DECISION D-LIC-2]`);
* the applications under `apps/` (category 2: GNU AGPL-3.0-only, without the Commons Clause): their per-app `apps/*/LICENSE` files are the
  GNU AGPL version 3 text. The applications are not part of the desktop artifacts, which contain only the core platform;
* releases tagged at or before `v0.1.0`, which `LICENSE.md` says were
  distributed under AGPL-3.0-or-later alone.

## 5. Obligations as the licence texts state them

These are quotations and section references, so that the open points below are
tied to the texts. They are not a reading of the texts.

AGPL-3.0 (`LICENSE`):

* section 5(b): "The work must carry prominent notices stating that it is
  released under this License and any conditions added under section 7."
* section 5(d): "If the work has interactive user interfaces, each must
  display Appropriate Legal Notices". Section 0 defines when an interface
  does: "a convenient and prominently visible feature that (1) displays an
  appropriate copyright notice, and (2) tells the user that there is no
  warranty for the work (except to the extent that warranties are provided),
  that licensees may convey the work under this License, and how to view a
  copy of this License."
* section 6: a covered work in object code form may be conveyed "provided that
  you also convey the machine-readable Corresponding Source under the terms of
  this License, in one of these ways" (6(a) to 6(e)).
* section 7, last paragraphs: "All other non-permissive additional terms are
  considered "further restrictions" within the meaning of section 10. If the
  Program as you received it, or any part of it, contains a notice stating
  that it is governed by this License along with a term that is a further
  restriction, you may remove that term."
* section 10: "You may not impose any further restrictions on the exercise of
  the rights granted or affirmed under this License."
* section 13: "if you modify the Program, your modified version must
  prominently offer all users interacting with it remotely through a computer
  network (if your version supports such interaction) an opportunity to
  receive the Corresponding Source of your version".

Commons Clause v1.0 (`LICENSE-COMMONS-CLAUSE`):

* "the grant of rights under the License will not include, and the License
  does not grant to you, the right to Sell the Software."
* "Sell" means "practicing any or all of the rights granted to you under the
  License to provide to third parties, for a fee or other consideration
  (including without limitation fees for hosting or consulting/support
  services related to the Software), a product or service whose value derives,
  entirely or substantially, from the functionality of the Software."
* "Any license notice or attribution required by the License must also include
  this Commons Clause License Condition notice."

## 6. Open points

`[OWNER DECISION D-LIC-1]` Product licence wording: section 1, the copyright
line, the short form used in package metadata, and whether the installers show
the licence on an acceptance page (see D-LIC-10 in the register).

`[OWNER DECISION D-LIC-3]` Whether the Commons Clause term may stay in a
combined binary that also contains code under plain AGPL-3.0 or other
licences, in light of AGPL section 7 ("further restrictions") and section 10,
quoted above. The text of `LICENSE.md` ("What this means for anything
depending on `agentic-os`") describes the owner's position for the family;
whether it settles the question for third-party components is for counsel. The same review covers the relationship between the
AGPL-3.0-only applications under `apps/`, which import the core, and the Commons Clause that the core carries; the owner's decision of 2026-11-10
fixes the intended licences, it does not answer that legal question.

**Unresolved, for counsel: AGPL sections 7 and 10 and the Commons Clause.** Section 7 treats a non-permissive additional term as a "further
restriction" and section 10 forbids imposing further restrictions on the rights the AGPL grants. The Commons Clause removes the right to
Sell. Whether the Clause can stand beside the AGPL in this arrangement, in a combined binary and in the relationship between the core and
the AGPL-3.0-only applications, is not decided by this repository. The scope text in `LICENSE.md`, Schedules A to C above and the
inventory are documentation of the intent; none of them resolves the question, and none may be cited as if it did. Until counsel
answers (D-LIC-3, D-LIC-1, questions N1 and N2 in the counsel packet), the artifacts remain private candidates.

`[OWNER DECISION D-LIC-5]` What "users interacting with it remotely through a
computer network" (section 13) means for the sidecar, which serves the UI on a
loopback address of the same machine. This file does not conclude.

`[OWNER DECISION D-LIC-12]` Source availability for the object code in the
artifacts (section 6 above). The repository that holds the source of this
release is <https://github.com/redevops-io/agentic-os>; the release tag and
commit are recorded in the build evidence. Whether a pointer to that
repository, a written offer, or both is the chosen way under section 6, and
the wording of any offer, is for the owner. Until decided, the artifacts carry
this pointer and no offer.

## 7. Where the decisions are recorded, and the distribution gate

Every decision that blocks distribution is listed, with its question, options, recommended default, who decides and what ships
meanwhile, in [docs/legal/DECISION_PACKAGES.md](docs/legal/DECISION_PACKAGES.md); counsel's questions are numbered in
[docs/legal/COUNSEL_BRIEF.md](docs/legal/COUNSEL_BRIEF.md), the exact texts they refer to are in
[docs/legal/EXACT_TEXTS.md](docs/legal/EXACT_TEXTS.md), and the owner's written record is the form
[docs/legal/OWNER_DECISION_FORM.md](docs/legal/OWNER_DECISION_FORM.md). The list is machine-readable in
`packaging/distribution-gate.json` (status OPEN until the owner has decided); a build with `REDEVOPS_DISTRIBUTION_BUILD=1` is refused
by `packaging/check-distribution-gate.py` while any applicable decision is OPEN. A private candidate build is not a distribution.
None of these documents says that any component or distribution is cleared.

Two facts changed since section 6 was written, and are stated here rather than interpreted: the artifacts carry no source and no
source offer inside the application or the disk image (the `SOURCE-OFFER.md` template is a separate file), and the pinned
`redevops-connectors` tag still has no licence file (D-LIC-2).
