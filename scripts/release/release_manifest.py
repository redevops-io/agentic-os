#!/usr/bin/env python3
"""The per-artifact release manifest (schema redevops.release-manifest/2): what each published file is, where it was built and what qualified it. Standard library only.

    release_manifest.py validate --manifest M --repo DIR --freeze FILE [--groups G,..] [--tag T] [--evidence DIR ...] [--files DIR] [--draft]
    release_manifest.py sources  --manifest M --groups G,..                   one line per build run artifact to fetch: group, workflow, run id, artifact
    release_manifest.py stage    --manifest M --groups G,.. --from DIR --into NEWDIR --channel CH   CH: github-prerelease or github-release (release-publish
                                                                          stages for the channel it was dispatched with); ghcr for an OCI group
                                                                          (windows-arm64, oci-desktop-release.yml), alone, and only for it
    release_manifest.py verify-records --manifest M --groups G,.. --staged DIR --repo DIR [--pubkey K]
    release_manifest.py source-check --manifest M --groups G,.. --files DIR    source offer, exact versions and notices of the staged files (source_gate.py)
    release_manifest.py verbatim-sources --manifest M --groups G,.. --files DIR [--set-aside DIR]   the staged source files verified as upstream's bytes (not privacy-scanned)
    release_manifest.py installers --manifest M --groups G,.. --files DIR   Gate 6: the staged role-installer files (another installer staged: refused)
    release_manifest.py notes    --manifest M --groups G,.. --channel CH [--published-assets FILE]   CH: github-prerelease | github-release
    release_manifest.py check-run --group G --workflow W --run-id N --run-json FILE --pin COMMIT [--signing-run-id N] [--arm64-signing-run-id N] --repo DIR
    release_manifest.py oci-check --manifest M --group G --staged DIR --signed-manifest FILE --store-track FILE   an OCI group's staged files against the
                                                                          owner-signed release-manifest.json and the arm64 signing run's Store-track rows
    release_manifest.py oci-tag  --manifest M --group G                  the GHCR tags: <product version>-<group> and <product version>-manifest
    release_manifest.py oci-tags --manifest M                            every GHCR tag of the desktop set, one a line (OCI_PLATFORM_TAGS, then -manifest)
    release_manifest.py release-json --releases PAGES.json --tag T          the one release of tag T, draft or not, from gh api --paginate --slurp .../releases
                                                                          (nothing when there is none; two of that tag: refused)
    release_manifest.py draft-check --manifest M --release-json J          before the owner publishes a github-release draft: it is a draft, not a prerelease,
                                                                          of the manifest's tag, holding every GitHub Release file of every group (sha256)
    release_manifest.py existing --before RELEASE.json --publish DIR --channel CH   before the upload: github-prerelease - still a published prerelease;
        [--manifest M --groups G --set-aside DIR]                             github-release - still a draft, not a prerelease; nothing replaced
                                                                          (source files already on it, same sha256: set aside, not uploaded)
    release_manifest.py published-check --scanned F --before F --published F --notes F --channel CH   after it: what was uploaded is what was scanned,
                                                                          and the page is still a prerelease (github-prerelease) or a draft (github-release)
    release_manifest.py harness-digest --repo DIR --commit C SCRIPT...         the sha256 a hand-run harness names

A release is made of PLATFORM GROUPS (macos-dmg, mas, windows, linux-deb, linux-appimage, snap, windows-arm64). Each group is built, frozen, qualified, signed by the owner and
published on its own, so a defect in one group neither holds back nor rebuilds another, and the groups of one release may come from different source commits. That is allowed
only with complete provenance, and the release notes say so. For each group the manifest names:

  status       pending (nothing of it is published) | qualified (ready to publish) | published (on its channel, not yet verified there) |
               released (published AND verified after publication: each artifact's post_publication names the channel, the downloaded sha256,
               equal to the manifest's, and a passing operational journey on an install of that download)
  channel      github-release | app-store-connect | snap-store | ghcr
  source       {commit, tree}: the commit the group's files were built from
  build        [{workflow, run_id, artifacts: [CI artifact names]}] or [{local_build: {builder, record, record_sha256}}] (the Store build is made on the owner's machine)
  records      github-release groups: {postsign: {path, sha256}, release_gate_report: {path, sha256}}, the owner-signed chain of THIS group
               (packaging/signing/presign_record.py verifies it at publication)
  artifacts    [{file, asset, role (installer|sbom|evidence|checksums|source-inventory|source-index|source), variant (installers), sha256, size, build_artifact,
                qualification: [{kind, path, sha256, harness}], post_publication (released only)}]

WINDOWS ARM64 (group windows-arm64, channel ghcr). The Windows on Arm installers (MSI and NSIS setup) are an OCI artifact on GHCR, the public package
ghcr.io/redevops-io/agentic-apps-desktop, tag <product version>-windows-arm64 (.github/workflows/oci-desktop-release.yml), never files of the GitHub Release: they are
not in the seven-variant list of required_gates.json, the pre-sign record machinery treats them as the separate Store-track set (presign_record.py make-arm64,
windows_arm64_store_track.py), and the release-manifest.json of the GitHub Release names them only under ghcr_artifacts, never under platforms (presign_record.py
manifest-check refuses an arm64 file there). The group is built at the windows group's freeze pin (the four Windows workflows carry one BUILD_COMMIT); its files come
from the named windows-signing-r0prime-arm64.yml run on release/0.6.0 (check-run --arm64-signing-run-id); its installers are the variants windows-arm64 (msi) and
windows-arm64 (nsis exe), each with the same qualification records an installer of any group needs (the real-build audit included), and before the push `oci-check`
requires the owner-signed release-manifest.json to name exactly these files and the signing run's six Store-track rows to have passed. They are qualified by
desktop-candidate-acceptance.yml (inputs windows_arm64_source_run_id / windows_arm64_source_artifact) like the other installers, with their own retention check
(scripts/release/windows_arm64_retention.py): every gate that runs on windows-x64 must also have run and passed on each arm64 variant.

THE DESKTOP SET ON GHCR (owner decision 2026-12-28). oci-desktop-release.yml pushes the whole set: windows-arm64 as above, and a byte-identical mirror of the
published GitHub Release's installers and SBOMs (macos-arm64, windows-x64, linux-amd64, linux-arm64), one tag per platform (OCI_PLATFORM_TAGS, `oci-tags`).
That mirror is not a channel of those groups: their channel, their records and this file's checks of them are unchanged. Their bytes are taken from the release
and must be the files of the owner-signed release-manifest.json (scripts/release/oci_desktop_artifact.py plan).

`validate` refuses: a group or file without provenance; an installer without a qualification record; a record whose sha256 is not the one named; a record that does not
bind THIS installer's sha256 and THIS group's commit (presign-record, postsign-record, release-gate-report, integrated-journey and real-build-audit bind both;
blackbox-result binds the sha256 only, so it never qualifies an installer alone); an installer without a REAL-BUILD AUDIT (below); a build entry of a workflow the
group may not be built by; an asset name publish/* would not see; a manifest of another tag than --tag; a commit other than freeze.json's (its earlier one-commit
shape pins every platform group); with --files, any file missing, extra, or of another sha256 or size. Record paths are relative (to --repo, then to each --evidence
root): a manifest names no machine's paths.

REAL-BUILD AUDIT (kind real-build-audit, schema redevops.real-build-audit/1). Green test suites missed every user-facing defect of two months of releases; only an
independent agent or person driving the actual installed build through its real UI, on the current OS, with the real OS credential store, caught them. So every
installer needs such a record, opened and checked here (it is never "bound by another record"): artifact_sha256 (this installer), source_commit (this group's),
os_version, auditor, real_build/real_ui/real_credential_store true and scratch_instance false (fakes and scratch instances do not count), findings_by_severity,
report_path and report_sha256 (the report is opened and hashed), and findings [{id, severity, status, evidence}]. Every audit of an installer lives at
audits/<installer sha256>/*.json, and ALL of them are read, so an audit with an open finding cannot be left out of the manifest. A Blocker or Major finding refuses
the installer unless its status is fixed-in-this-artifact (or harness-defect) and its evidence is {path, sha256} of a redevops.audit-retest/1 record {artifact_sha256:
this installer, finding: its id, audit: the path of the audit it answers, result: pass}, opened and checked (a re-test cannot name the audit's
sha256, which names the re-test's; the path is unique per installer and audit, so it never clears the same id in another audit). The audit itself is not automated here: the record is what the auditor writes.

HARNESS PROVENANCE is kept apart from artifact provenance. Every qualification reference names the harness revision that produced the record
(git:<40-hex commit> of a clean checkout, or sha256:<64-hex> of the driver scripts of a hand-run audit), and an opened record must carry the same one.
The repository confirms it (--repo is required): a git commit must be reachable from refs/remotes/origin/main or refs/remotes/origin/release/0.6.0 (fully qualified: a tag of that name is not the branch); a hand-run harness names its scripts
and their commit (harness: {scripts_sha256, scripts_commit, scripts}), which must be such a commit and hold those scripts with that digest (harness-digest prints
it); an owner-signed record's gate tool sha256 must be this checkout's gate_retention.py. A corrected, published harness re-qualifies the SAME installer sha256
under its new revision: the harness commit need not be the source commit, the product is not rebuilt. A dirty, unrecorded or unpublished harness is refused, and
so is a record of another sha256.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

SCHEMA = "redevops.release-manifest/2"
AUDIT_SCHEMA = "redevops.real-build-audit/1"
HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
GROUPS = ("macos-dmg", "mas", "windows", "linux-deb", "linux-appimage", "snap", "windows-arm64")
GITHUB_GROUPS = ("macos-dmg", "windows", "linux-deb", "linux-appimage")
CHANNELS = {"macos-dmg": "github-release", "windows": "github-release", "linux-deb": "github-release", "linux-appimage": "github-release",
            "mas": "app-store-connect", "snap": "snap-store", "windows-arm64": "ghcr"}
#: groups published as an OCI artifact on GHCR (oci-desktop-release.yml): every file of the group is a layer of that artifact, none is a file of the GitHub Release
OCI_GROUPS = ("windows-arm64",)
#: the installer variants of an OCI group. They are not platform groups of required_gates.json (the seven-variant list is not changed by them)
OCI_VARIANTS = {"windows-arm64": ("windows-arm64 (msi)", "windows-arm64 (nsis exe)")}
#: the freeze pin an OCI group is built at: the arm64 prebuild and signing workflows carry the windows group's BUILD_COMMIT
OCI_FREEZE_GROUP = {"windows-arm64": "windows"}
#: where an OCI group is published, and the key of the owner-signed release-manifest.json (schema /1) that names its files (scripts/release/verify_signed.py)
OCI_REPOSITORY = "ghcr.io/redevops-io/agentic-apps-desktop"
SIGNED_MANIFEST_OCI_KEY = "ghcr_artifacts"
#: the platform tags of the whole desktop set on GHCR (owner decision 2026-12-28), each <product version>-<platform>, beside <product version>-manifest.
#: windows-arm64 is the OCI group above; the others mirror the published GitHub Release byte for byte (scripts/release/oci_desktop_artifact.py plan): GHCR is an
#: additional mirror of those groups, their channel stays github-release. A snap is never mirrored (the Snap Store distributes it).
OCI_PLATFORM_TAGS = ("macos-arm64", "windows-x64", "windows-arm64", "linux-amd64", "linux-arm64")
#: what release-publish fetches from a workflow run by itself; the notarized dmg is made on the owner's machine and is staged by hand (SIGNING-PROCEDURE-R0PRIME.md).
#: snap: only its source files (inventories, source index, mirrored sources) go to the GitHub Release; the .snap itself goes to the Snap Store (snap-railsapps.yml)
WORKFLOW_PUBLISHABLE = ("windows", "linux-deb", "linux-appimage", "snap")
#: groups whose INSTALLERS are not files of the GitHub Release (their other files may be)
INSTALLERS_ELSEWHERE = ("snap",)
#: pending: nothing of it is out; qualified: ready to publish; published: on its channel, not yet verified there; released: published AND verified after publication
#: (the file downloaded back from the channel has the manifest's sha256, and a basic operational journey passed on an install of that download)
STATUSES = ("pending", "qualified", "published", "released")
POST_PUBLICATION_WORKFLOW = "published-artifacts-acceptance.yml"
#: source-inventory, source-index, source: the AppImage and snap groups' operating-system inventories, source index and mirrored sources (scripts/release/source_gate.py)
ROLES = ("installer", "sbom", "evidence", "checksums", "source-inventory", "source-index", "source")
KINDS = ("presign-record", "postsign-record", "release-gate-report", "integrated-journey", "blackbox-result", "real-build-audit")
SEVERITIES = ("blocker", "major", "minor", "cosmetic")
BLOCKING_SEVERITIES = ("blocker", "major")
FIXED = "fixed-in-this-artifact"
HEX64 = re.compile(r"^[0-9a-f]{64}$")
HEX40 = re.compile(r"^[0-9a-f]{40}$")
#: a harness revision: the clean commit of the harness checkout, or the sha256 of the driver scripts of a hand-run audit
HARNESS = re.compile(r"^(git:[0-9a-f]{40}|sha256:[0-9a-f]{64})$")
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+ ()-]*$")
#: a release asset name: what publish/* globs and GitHub keeps as given (no space, no slash, no leading dot); release-manifest.* is the slices' own
SAFE_ASSET = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+()-]*$")
WINDOWS_SIGNING_WORKFLOW = "windows-signing-r0prime.yml"
WINDOWS_ARM64_SIGNING_WORKFLOW = "windows-signing-r0prime-arm64.yml"
#: the workflows a group's files may come from (a build entry naming any other workflow is refused)
BUILD_WORKFLOWS = {"linux-deb": ("native-packaging.yml",), "linux-appimage": ("native-packaging.yml",), "windows": (WINDOWS_SIGNING_WORKFLOW,),
                   "macos-dmg": ("native-packaging.yml",), "snap": ("snap-railsapps.yml",), "mas": (), "windows-arm64": (WINDOWS_ARM64_SIGNING_WORKFLOW,)}
#: the one CI artifact a group may also take from another workflow: the hosted exact-source copies of its copyleft components (owner ruling 2026-12-26;
#: native-packaging.yml job third-party-copies), which the Windows signing run does not make. Nothing else of the group may come from there.
COPIES_WORKFLOWS = {"windows": {"native-packaging.yml": ("third-party-sources",)}}
#: the one CI artifact a group may take its SBOM from in another workflow: the windows x64 SBOM (sbom-windows-x64.cdx.json) is made by the native-packaging
#: windows-2022 leg and is in its artifact redevops-windows-2022, which the Windows signing run does not carry. Only files of role sbom may come from it (the
#: unsigned installers in the same artifact never do), and the run is checked like a Linux build run: a completed, successful workflow_dispatch (or branch push)
#: run of native-packaging.yml on main or release/0.6.0 that built the group's frozen commit (run_problems).
SBOM_WORKFLOWS = {"windows": {"native-packaging.yml": ("redevops-windows-2022",)}}
#: the GitHub Release channels release-publish publishes to (its `channel` input): a prerelease takes release candidates, a release (made as a draft first) releases
RELEASE_CHANNELS = ("github-prerelease", "github-release")
#: Owner ruling 2026-12-26: the exact third-party source check (scripts/release/third_party_sources.py, hosted copies included) is required for the
#: snap now (source_gate.snap_sources_published) and for every other installer group FROM THE NEXT RELEASE. This is the single switch: set it to True
#: for that release (docs/CHANGELOG.md, next release); until then `--third-party-check` turns the check on for a run.
THIRD_PARTY_CHECK_REQUIRED = False
#: the events a build run may come from: a pull_request run builds a merge commit that is on no branch
RUN_EVENTS = ("push", "workflow_dispatch")
#: a harness revision, and a build workflow's definition, count only at a commit reachable from one of these reviewed branches
#: fully qualified: a TAG named origin/main would otherwise be resolved first (refs/tags before refs/remotes), and the publication checkout fetches every tag
PUBLISHED_REFS = ("refs/remotes/origin/main", "refs/remotes/origin/release/0.6.0")
#: the gate tool whose sha256 the owner-signed records name as their harness (presign_record.py verify compares it with the checkout's)
GATE_TOOL = "packaging/acceptance/gate_retention.py"
#: every real-build audit of an installer lives at audits/<installer sha256>/*.json (in the repository or an evidence root): ALL of them are read
AUDITS_DIR = "audits"
RETEST_SCHEMA = "redevops.audit-retest/1"
#: where the scripts of a hand-run harness may live: the acceptance drivers, never the gate tools beside them (gate_retention.py, required_gates.json). The real-build
#: UI audit drivers (the agenticqa pack; none is committed yet) are committed under packaging/acceptance/ui_audit/ to be named as a harness.
HARNESS_SCRIPT_DIRS = ("packaging/acceptance/integrated_journey/", "packaging/acceptance/functional_pack/", "packaging/acceptance/ui_audit/")
HARNESS_SCRIPT_FILES = re.compile(r"^packaging/acceptance/[a-z0-9_]+_ui\.mjs$")
#: the drivers' own modules beside them, named one by one (a closed list: a new file in packaging/acceptance/ is never a harness by default, so a gate tool added there
#: cannot be named as one; tests/test_release_manifest.py checks that every relative import of an allowed driver is allowed)
HARNESS_SCRIPT_HELPERS = ("packaging/acceptance/waits.mjs", "packaging/acceptance/sqlite_busy.mjs", "packaging/acceptance/ui_workflow.mjs")
#: the Windows group's owner-signed records are where the Windows-only publication steps read them
WINDOWS_RECORDS = {"postsign": "packaging/signing/presign/postsign-record.json", "release_gate_report": "packaging/signing/presign/release-gate-report.json"}
#: a build run counts only from these branches: the Actions cache is scoped to the branch, not the commit, so a run on an unprotected branch can restore a cache
#: that branch saved, even when it builds the reviewed commit
RUN_BRANCH = re.compile(r"^(main|release/0\.6\.0)$")       # the branches that change only through review and fast-forward
#: a Blocker or Major finding passes only with one of these statuses AND a re-test record on this very installer (a harness defect is re-run, never waived)
CLEARED = (FIXED, "harness-defect")


class Refused(Exception):
    pass


def _gate():
    """scripts/release/source_gate.py: source availability, exact versions and notices (loaded on use; it loads the packaging/sbom modules)."""
    if "source_gate" not in sys.modules:
        import importlib.util
        spec = importlib.util.spec_from_file_location("source_gate", HERE / "source_gate.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["source_gate"] = mod
        spec.loader.exec_module(mod)
    return sys.modules["source_gate"]


class Git:
    """What the repository says: a commit's tree, whether a commit is reachable from a reviewed branch, a file's sha256 at a commit."""

    def __init__(self, repo, refs=PUBLISHED_REFS):
        self.repo, self.refs, self._pub = (Path(repo) if repo else None), tuple(refs), {}

    def _run(self, *args, binary=False):
        if self.repo is None:
            return None
        try:
            r = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return (r.stdout if binary else r.stdout.decode().strip()) if r.returncode == 0 else None

    def tree(self, commit: str):
        return self._run("rev-parse", f"{commit}^{{tree}}") if HEX40.match(str(commit)) else None

    def published(self, commit: str) -> bool:
        if not HEX40.match(str(commit)) or self.repo is None:
            return False
        if commit not in self._pub:
            is_commit = self._run("cat-file", "-t", commit) == "commit"
            self._pub[commit] = is_commit and any(self._run("merge-base", "--is-ancestor", commit, ref) is not None for ref in self.refs)
        return self._pub[commit]

    def names(self) -> str:
        """The reviewed branches, as a person reads them."""
        return ", ".join(r.removeprefix("refs/remotes/") for r in self.refs)

    def blob_sha256(self, commit: str, path: str):
        """The sha256 of a REGULAR file at a commit (mode 100644 or 100755): a directory (a tree) or a symbolic link (120000) is not a script."""
        if not HEX40.match(str(commit)):
            return None
        listing = self._run("ls-tree", "-z", "--full-tree", commit, "--", path, binary=True)
        entries = [e for e in (listing or b"").split(b"\0") if e]
        if len(entries) != 1:
            return None
        meta, _, name = entries[0].partition(b"\t")
        mode, kind, oid = (meta.decode().split() + ["", "", ""])[:3]
        if name.decode() != path or kind != "blob" or mode not in ("100644", "100755") or not HEX40.match(oid):
            return None
        blob = self._run("cat-file", "blob", oid, binary=True)
        return hashlib.sha256(blob).hexdigest() if blob is not None else None


def scripts_digest(blobs: dict) -> str:
    """The sha256 of a hand-run harness: of the lines "<sha256 of the file>  <path>" of its scripts, sorted by path (sha256sum's format)."""
    return hashlib.sha256("".join(f"{blobs[p]}  {p}\n" for p in sorted(blobs)).encode()).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def asset_name(artifact: dict) -> str:
    """The name the file has on the release: GitHub turns spaces into dots, so the manifest names it that way from the start."""
    return artifact.get("asset") or str(artifact.get("file", "")).replace(" ", ".")


def asset_problem(artifact: dict):
    name = asset_name(artifact)
    if not SAFE_ASSET.match(name) or name.startswith("release-manifest."):
        return f"asset name {name!r}: letters, digits and ._+()- only, no space, slash or leading dot, and not release-manifest.* (publish/* must see every file)"
    return None


def parse_groups(text: str) -> list:
    groups = [g.strip() for g in (text or "").split(",") if g.strip()]
    if not groups or len(set(groups)) != len(groups) or any(g not in GROUPS for g in groups):
        raise Refused(f"--groups must name one or more of {', '.join(GROUPS)}, each once (got {text!r})")
    return groups


def load(path) -> dict:
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Refused(f"{Path(path).name}: not readable JSON ({type(e).__name__})")
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        raise Refused(f"the manifest is not {SCHEMA}")
    return doc


def platform_variants(repo: Path) -> dict:
    spec = json.loads((repo / "packaging" / "acceptance" / "required_gates.json").read_text(encoding="utf-8")).get("platform_groups") or {}
    return spec.get("groups") or {}


# ── what a qualification record binds ────────────────────────────────────────────────────────────────────────────────────────────────

def audit_problems(doc, sha: str, roots: list, where: str = "") -> list:
    """What makes a real-build audit record count, besides naming the installer and the commit: the real build, UI and credential store; an auditor and an OS; the report,
    opened and of the sha256 named; findings counted by severity; and no open Blocker or Major finding. A Blocker or Major counts as cleared only as fixed-in-this-artifact
    (or harness-defect) with a re-test record of THIS installer (evidence: {path, sha256} of a redevops.audit-retest/1 record that passed), opened and checked here."""
    out = []
    if not isinstance(doc, dict) or doc.get("schema") != AUDIT_SCHEMA:
        return [f"not a {AUDIT_SCHEMA} record"]
    if not (doc.get("real_build") is True and doc.get("real_ui") is True and doc.get("real_credential_store") is True and doc.get("scratch_instance") is False):
        out.append("not an audit of the real installed build through its real UI with the real OS credential store (fakes and scratch instances do not count)")
    for key in ("os_version", "auditor"):
        if not str(doc.get(key) or "").strip():
            out.append(f"no {key}")
    if doc.get("artifact_sha256") != sha:
        out.append(f"an audit of {str(doc.get('artifact_sha256'))[:12]}, not of this installer")
    out += opened_problems("the audit report", doc.get("report_path"), doc.get("report_sha256"), roots)
    findings = doc.get("findings")
    counts = doc.get("findings_by_severity")
    if not isinstance(findings, list) or not isinstance(counts, dict) or set(counts) != set(SEVERITIES):
        out.append(f"findings and findings_by_severity ({', '.join(SEVERITIES)}) are required")
        return out
    if not all(type(counts[s]) is int and counts[s] >= 0 for s in SEVERITIES):
        out.append(f"findings_by_severity {counts}: each count is a whole number (not a boolean)")
    ids = [f.get("id") for f in findings if isinstance(f, dict)]
    dup = sorted({str(i) for i in ids if ids.count(i) > 1})
    if dup:
        out.append(f"finding ids {dup} are used twice: each finding is cleared on its own")
    tally = {s: 0 for s in SEVERITIES}
    for f in findings:
        if not isinstance(f, dict) or not str(f.get("id") or "").strip():
            out.append(f"a finding {f!r:.60} is not an object with an id")
            continue
        sev = str(f.get("severity", "")).lower()
        if sev not in tally:
            out.append(f"finding {f.get('id')!r}: severity {f.get('severity')!r} is not one of {SEVERITIES}")
            continue
        tally[sev] += 1
        if sev in BLOCKING_SEVERITIES:
            why = retest_problems(f, sha, roots, where) if f.get("status") in CLEARED else [f"status {f.get('status')!r}"]
            if why:
                out.append(f"open {sev} finding {f.get('id')!r} ({'; '.join(why)}): only {' or '.join(CLEARED)} with a passed re-test record of this installer lets it through")
    if any(type(counts[s]) is not int for s in SEVERITIES) or tally != {s: counts.get(s) for s in SEVERITIES}:
        out.append(f"findings_by_severity {counts} does not count the findings listed {tally}")
    return out


def opened_problems(what: str, path, digest, roots: list) -> list:
    if not HEX64.match(str(digest)):
        return [f"{what}: no sha256"]
    try:
        found = open_ref(str(path or ""), roots)
    except Refused as e:
        return [f"{what}: {e}"]
    if found is None:
        return [f"{what} {path} cannot be opened"]
    if sha256_file(found) != digest:
        return [f"{what} {path} is not the file named (sha256 {str(digest)[:12]})"]
    return []


def retest_problems(finding: dict, sha: str, roots: list, where: str = "") -> list:
    """A re-test answers ONE finding of ONE audit: it names the installer, the finding id and the audit's path (audits/<sha256>/<name>.json). It cannot name the audit's
    sha256, because the audit names the re-test's: the path is unique per installer and per audit, so the same id in another audit is not cleared by it."""
    ev = finding.get("evidence") if isinstance(finding.get("evidence"), dict) else {}
    out = opened_problems("re-test record", ev.get("path"), ev.get("sha256"), roots)
    if out:
        return out
    try:
        rec = json.loads(open_ref(str(ev["path"]), roots).read_text(encoding="utf-8"))
    except ValueError:
        return ["the re-test record is not JSON"]
    if not isinstance(rec, dict) or rec.get("schema") != RETEST_SCHEMA:
        return [f"the re-test record is not {RETEST_SCHEMA}"]
    if rec.get("artifact_sha256") != sha or rec.get("finding") != finding.get("id") or rec.get("result") != "pass":
        return [f"the re-test record is not a passed re-test of finding {finding.get('id')!r} on this installer"]
    if not where or rec.get("audit") != where:
        return [f"the re-test record answers the audit {rec.get('audit')!r}, not {where or 'this one'} (a re-test names the audit whose finding it clears)"]
    return []


def harness_of(kind: str, doc) -> tuple:
    """(the harness revision a record carries, why it does not count). Harness provenance is kept apart from artifact provenance: a record binds the ARTIFACT by its
    sha256 and names the HARNESS that judged it, so a corrected harness requalifies the same artifact without a rebuild. A dirty or unknown harness does not count."""
    if not isinstance(doc, dict):
        return None, "not a JSON object"
    if kind in ("presign-record", "postsign-record"):
        tool = (doc.get("produced_by") or {}).get("tool_sha256")
        return (f"sha256:{tool}", "") if HEX64.match(str(tool)) else (None, "the record names no gate tool sha256 (produced_by.tool_sha256)")
    if kind == "release-gate-report":
        tool = doc.get("tool_sha256")
        return (f"sha256:{tool}", "") if HEX64.match(str(tool)) else (None, "the report names no gate tool sha256 (tool_sha256)")
    if kind == "integrated-journey":
        h = doc.get("harness_commit")
        if not HEX40.match(str(h)) or doc.get("harness_dirty") is not False:
            return None, "the journey's harness commit is unknown or its checkout was dirty"
        return f"git:{h}", ""
    h = doc.get("harness") if isinstance(doc.get("harness"), dict) else {}           # real-build-audit, blackbox-result
    if "commit" in h or "dirty" in h:                    # a harness checkout is named: it counts as that, or not at all (no fall-back to a scripts digest)
        if HEX40.match(str(h.get("commit"))) and h.get("dirty") is False:
            return f"git:{h['commit']}", ""
        return None, "the harness checkout is unknown or dirty"
    if HEX64.match(str(h.get("scripts_sha256"))):
        return f"sha256:{h['scripts_sha256']}", ""
    return None, "no harness revision (harness: {commit, dirty: false} or {scripts_sha256, scripts_commit, scripts})"


def harness_script_allowed(path: str) -> bool:
    if ".." in path.split("/") or path.startswith("/"):
        return False
    return path.startswith(HARNESS_SCRIPT_DIRS) or bool(HARNESS_SCRIPT_FILES.match(path)) or path in HARNESS_SCRIPT_HELPERS


def harness_problems(kind: str, doc: dict, revision: str, git: Git, repo) -> list:
    """A harness revision counts only if the repository confirms it: a git commit reachable from a reviewed branch; a gate tool sha256 that is the checkout's gate tool
    (presign_record.py verifies the same at publication); a hand-run harness's scripts committed at such a commit, with the sha256 the record names."""
    if repo is None:
        return ["the harness revision is checked against the repository: give --repo"]
    if revision.startswith("git:"):
        return [] if git.published(revision[4:]) else [f"harness commit {revision[4:16]} is not reachable from {git.names()}: an unpublished harness does not qualify"]
    digest = revision[7:]
    if kind in ("presign-record", "postsign-record", "release-gate-report"):
        tool = Path(repo) / GATE_TOOL
        return [] if tool.is_file() and sha256_file(tool) == digest else [f"made by a gate tool ({digest[:12]}) that is not this checkout's {GATE_TOOL}"]
    h = doc.get("harness") if isinstance(doc.get("harness"), dict) else {}
    commit, scripts = h.get("scripts_commit"), h.get("scripts")
    if not (isinstance(scripts, list) and scripts and all(isinstance(s, str) and s for s in scripts)):
        return ["a hand-run harness names its scripts (harness.scripts: paths in the repository) and their commit (harness.scripts_commit)"]
    outside = sorted(s for s in scripts if not harness_script_allowed(s))
    if outside:
        return [f"the harness scripts {outside} are not acceptance drivers ({', '.join(HARNESS_SCRIPT_DIRS)}, packaging/acceptance/*_ui.mjs, {', '.join(HARNESS_SCRIPT_HELPERS)})"]
    if not git.published(str(commit)):
        return [f"the harness scripts' commit {str(commit)[:12]} is not reachable from {git.names()}"]
    blobs = {s: git.blob_sha256(commit, s) for s in scripts}
    missing = sorted(s for s, b in blobs.items() if b is None)
    if missing:
        return [f"the harness scripts {missing} are not regular files in commit {commit[:12]} (a directory or a symbolic link is not a script)"]
    return [] if scripts_digest(blobs) == digest else [f"the harness scripts at {commit[:12]} have the digest {scripts_digest(blobs)[:12]}, not {digest[:12]}"]


def binding(kind: str, doc, group: str, variant: str, sha: str, commit: str, roots: list = (), where: str = "") -> tuple:
    """(binds the sha256, binds the commit, why not) of one record for one installer."""
    if not isinstance(doc, dict):
        return False, False, "not a JSON object"
    if kind in ("presign-record", "postsign-record"):
        if doc.get("schema") not in ("redevops.presign-record/1", "redevops.presign-record/2") or doc.get("verdict") != "QUALIFIED":
            return False, False, "not a QUALIFIED pre-sign or post-sign record"
        if doc.get("groups") is not None and group not in doc["groups"]:
            return False, False, f"a record of the groups {doc.get('groups')}, not of {group}"
        want_stage = kind.split("-")[0]
        if doc.get("stage") != want_stage:
            return False, False, f"stage {doc.get('stage')!r}, not {want_stage}"
        if want_stage == "presign":
            named = (doc.get("artifacts") or {}).get(variant)
        else:
            named = ((doc.get("signed_links") or {}).get(variant) or {}).get("signed_sha256")
        return named == sha, (doc.get("candidate") or {}).get("commit") == commit, f"names {str(named)[:12]} for {variant}"
    if kind == "release-gate-report":
        if doc.get("scope") != "release" or doc.get("verdict") not in ("QUALIFIED", "QUALIFIED WITH LISTED EXCEPTIONS") or doc.get("blocking"):
            return False, False, "not a qualified release-scope report"
        if doc.get("groups") is not None and group not in doc["groups"]:
            return False, False, f"a report of the groups {doc.get('groups')}, not of {group}"
        named = ((doc.get("evidence_record") or {}).get("signed_artifacts") or {}).get(variant)
        return named == sha, doc.get("candidate_commit") == commit, f"names {str(named)[:12]} for {variant}"
    if kind == "integrated-journey":
        if doc.get("schema") != "redevops.integrated-journey/1" or doc.get("verdict") != "PASS" or doc.get("qualifying") is not True or doc.get("repo_dirty") is not False:
            return False, False, "not a passed, qualifying journey on a clean checkout"
        if doc.get("variant") not in (None, variant):
            return False, False, f"a journey on {doc.get('variant')}, not {variant}"
        return doc.get("installer_sha256") == sha, doc.get("repo_commit") == commit, f"ran on {str(doc.get('installer_sha256'))[:12]}"
    if kind == "blackbox-result":
        if doc.get("schema") != "redevops.blackbox-result/1":
            return False, False, "not a black-box result"
        named = {a.get("variant"): a.get("sha256") for a in doc.get("artifacts", []) if isinstance(a, dict)}
        return named.get(variant) == sha, False, f"names {str(named.get(variant))[:12]} for {variant}"
    if kind == "real-build-audit":
        why = audit_problems(doc, sha, list(roots), where)
        if why:
            return False, False, "; ".join(why)
        return doc.get("artifact_sha256") == sha, doc.get("source_commit") == commit, f"audited {str(doc.get('artifact_sha256'))[:12]}"
    return False, False, f"unknown kind {kind}"


def open_ref(path: str, roots: list):
    """The record file, looked up under each root in turn (the repository first). An absolute path or one that leaves its root is refused: a manifest names no machine."""
    p = Path(path)
    if not path or p.is_absolute() or ".." in p.parts:
        raise Refused(f"record path {path!r} must be relative, inside the repository or an evidence root")
    for root in roots:
        if root and (Path(root) / p).is_file():
            return Path(root) / p
    return None


# ── validate ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def installer_problems(label: str, a: dict, name: str, commit: str, records: dict, roots: list, draft: bool, gh: bool, git: Git = None, repo=None) -> list:
    out = []
    refs = a.get("qualification")
    if not isinstance(refs, list) or not refs:
        return [f"{label}: no qualification record"]
    bound_commit = audited = False
    for ref in refs:
        kind, path, digest = (ref or {}).get("kind"), (ref or {}).get("path"), (ref or {}).get("sha256")
        if kind not in KINDS or not HEX64.match(str(digest)):
            out.append(f"{label}: a qualification reference needs a kind of {KINDS} and a sha256")
            continue
        if not HARNESS.match(str(ref.get("harness"))):
            out.append(f"{label}: {path}: the reference names no harness revision (harness: git:<commit> of a clean checkout, or sha256:<driver scripts>)")
            continue
        try:
            found = open_ref(str(path or ""), roots)
        except Refused as e:
            out.append(f"{label}: {e}")
            continue
        if found is None:
            if kind == "real-build-audit":
                out.append(f"{label}: the real-build audit record {path} cannot be opened: it is checked here, never taken on trust")
            elif not draft and kind in ("postsign-record", "release-gate-report"):
                out.append(f"{label}: the owner-signed {kind} {path} is not in the repository")
            continue                                     # bound, if at all, by another record that is opened here
        if sha256_file(found) != digest:
            out.append(f"{label}: {path} is not the record named (sha256 {digest[:12]})")
            continue
        try:
            doc = json.loads(found.read_text(encoding="utf-8"))
        except ValueError:
            out.append(f"{label}: {path} is not JSON")
            continue
        harness, why_not = harness_of(kind, doc)
        if harness is None or harness != ref.get("harness"):
            out.append(f"{label}: {path}: harness revision {harness or why_not} is not the one the reference names ({ref.get('harness')})")
            continue
        unconfirmed = harness_problems(kind, doc, harness, git or Git(repo), repo)
        if unconfirmed:
            out += [f"{label}: {path}: {u}" for u in unconfirmed]
            continue
        if kind == "real-build-audit" and not re.fullmatch(rf"{AUDITS_DIR}/{a.get('sha256')}/[^/]+\.json", str(path)):
            out.append(f"{label}: the real-build audit {path} is not under {AUDITS_DIR}/<this installer's sha256>/, where every audit of it is read")
            continue
        by_sha, by_commit, why = binding(kind, doc, name, str(a.get("variant")), str(a.get("sha256")), commit, roots, str(path))
        if not by_sha:
            out.append(f"{label}: {path} does not qualify this installer's sha256 ({why})")
        elif kind != "blackbox-result" and not by_commit:
            out.append(f"{label}: {path} is of another commit than the group's {commit[:12]}")
        bound_commit = bound_commit or (by_sha and by_commit)
        audited = audited or (kind == "real-build-audit" and by_sha and by_commit)
    if not bound_commit:
        out.append(f"{label}: no qualification record opened here binds both this sha256 and the commit {commit[:12]}")
    if not audited:
        out.append(f"{label}: no real-build UI audit and functional test record bound to this exact sha256 and commit, with no open Blocker or Major finding")
    out += every_audit_problems(label, str(a.get("sha256")), roots)
    if gh and not draft:
        post = records.get("postsign") or {}
        if not any((r or {}).get("kind") == "postsign-record" and r.get("path") == post.get("path") and r.get("sha256") == post.get("sha256") for r in refs):
            out.append(f"{label}: the group's owner-signed post-sign record is not among its qualification records")
    return out


def every_audit_problems(label: str, sha: str, roots: list) -> list:
    """Every audit of this installer counts, not only the one the manifest names: an audit with an open Blocker or Major cannot be left out of the manifest."""
    out = []
    if not HEX64.match(sha):
        return out
    for root in roots:
        d = Path(root) / AUDITS_DIR / sha
        entries = sorted(d.rglob("*")) if d.is_dir() else []
        for f in entries:
            if f.parent != d or not f.is_file() or f.suffix != ".json":
                out.append(f"{label}: {AUDITS_DIR}/{sha[:12]}.../{f.relative_to(d)}: only audit records (*.json) directly in the directory, which are all read")
        for f in (e for e in entries if e.parent == d and e.is_file() and e.suffix == ".json"):
            try:
                doc = json.loads(f.read_text(encoding="utf-8"))
            except ValueError:
                out.append(f"{label}: {AUDITS_DIR}/{sha[:12]}.../{f.name} is not JSON")
                continue
            why = audit_problems(doc, sha, roots, f"{AUDITS_DIR}/{sha}/{f.name}")
            if why:
                out.append(f"{label}: the audit {AUDITS_DIR}/{sha[:12]}.../{f.name} refuses this installer: {'; '.join(why)}")
    return out


def freeze_pins(freeze: dict, platform_groups) -> dict:
    """{group: {commit, tree}}; the earlier one-commit freeze.json (build_commit, tree) pins every platform group at that commit, as check_freeze.py reads it."""
    if not freeze:
        return {}
    if "groups" in freeze:
        return freeze.get("groups") or {}
    if "build_commit" in freeze:
        return {g: {"commit": freeze.get("build_commit"), "tree": freeze.get("tree")} for g in platform_groups}
    return {}


def group_problems(name: str, g: dict, repo, roots: list, draft: bool, freeze: dict, variants_of: dict, git: Git = None) -> list:
    out = []
    bad = out.append
    if g.get("channel") != CHANNELS[name]:
        bad(f"{name}: channel {g.get('channel')!r}, expected {CHANNELS[name]}")
    src = g.get("source") or {}
    commit, tree = str(src.get("commit")), str(src.get("tree"))
    if not (HEX40.match(commit) and HEX40.match(tree)):
        bad(f"{name}: no source commit and tree (provenance)")
    elif repo is not None:
        real = (git or Git(repo)).tree(commit)
        if real is None:
            bad(f"{name}: the source commit {commit[:12]} is not in the repository")
        elif real != tree:
            bad(f"{name}: the tree of {commit[:12]} is {real[:12]}, the manifest says {tree[:12]}")
        elif not (git or Git(repo)).published(commit):
            bad(f"{name}: the source commit {commit[:12]} is not reachable from {(git or Git(repo)).names()}: only a reviewed commit is released")
    else:
        bad(f"{name}: the source commit is checked against the repository: give --repo")
    pinned_as = OCI_FREEZE_GROUP.get(name, name)                  # an OCI group is built at the pin of the group whose workflows build it
    pin = freeze_pins(freeze, variants_of).get(pinned_as)
    if name in variants_of and not pin:
        bad(f"{name}: freeze.json pins no commit for this platform group (give --freeze; a group is published from the commit it was frozen at)")
    elif name in OCI_GROUPS and not pin:
        bad(f"{name}: freeze.json pins no commit for the {pinned_as} group, which {name} is built at (give --freeze)")
    elif pin and (pin.get("commit"), pin.get("tree")) != (commit, tree):
        bad(f"{name}: freeze.json pins {str(pin.get('commit'))[:12]}, the manifest names {commit[:12]}: a group is published from the commit it was frozen at")
    build = g.get("build")
    ci_artifacts, copies_artifacts, sbom_artifacts = set(), set(), set()
    if not isinstance(build, list) or not build:
        bad(f"{name}: no build provenance (build: a workflow run or a local build record)")
    else:
        for b in build:
            if not isinstance(b, dict):
                bad(f"{name}: a build entry is not an object")
            elif "local_build" in b:
                lb = b.get("local_build") or {}
                if not (lb.get("builder") and lb.get("record") and HEX64.match(str(lb.get("record_sha256")))):
                    bad(f"{name}: a local build names its builder script, its record and the record's sha256")
            elif not (str(b.get("workflow", "")).endswith(".yml") and re.fullmatch(r"[0-9]+", str(b.get("run_id", ""))) and b.get("artifacts")):
                bad(f"{name}: a workflow build names the workflow file, the run id and the CI artifacts it took")
            elif b["workflow"] not in BUILD_WORKFLOWS.get(name, ()) and copies_only(name, b["workflow"], b["artifacts"]):
                ci_artifacts |= set(b["artifacts"])
                copies_artifacts |= set(b["artifacts"])
            elif b["workflow"] not in BUILD_WORKFLOWS.get(name, ()) and sbom_only(name, b["workflow"], b["artifacts"]):
                ci_artifacts |= set(b["artifacts"])
                sbom_artifacts |= set(b["artifacts"])
            elif b["workflow"] not in BUILD_WORKFLOWS.get(name, ()):
                bad(f"{name}: built by {b['workflow']}; the {name} group's files come from {BUILD_WORKFLOWS.get(name) or 'a local build only'}")
            else:
                ci_artifacts |= set(b["artifacts"])
    arts = g.get("artifacts")
    if not isinstance(arts, list) or not arts:
        bad(f"{name}: no artifacts")
        arts = []
    installers = [a for a in arts if isinstance(a, dict) and a.get("role") == "installer"]
    if not installers:
        bad(f"{name}: no installer")
    gh = name in GITHUB_GROUPS
    want_variants = sorted(variants_of.get(name) or []) if gh else []
    if gh and sorted(str(a.get("variant")) for a in installers) != want_variants:
        bad(f"{name}: the installers are of {sorted(str(a.get('variant')) for a in installers)}; the group is {want_variants}")
    if name in OCI_GROUPS and sorted(str(a.get("variant")) for a in installers) != sorted(OCI_VARIANTS[name]):
        bad(f"{name}: the installers are of {sorted(str(a.get('variant')) for a in installers)}; the group is {sorted(OCI_VARIANTS[name])}")
    records = g.get("records") or {}
    if gh and not draft:
        for key in ("postsign", "release_gate_report"):
            r = records.get(key) or {}
            if not (r.get("path") and HEX64.match(str(r.get("sha256")))):
                bad(f"{name}: no owner-signed {key} record (path and sha256)")
            elif name == "windows" and r.get("path") != WINDOWS_RECORDS[key]:
                bad(f"windows: the {key} record is {r.get('path')}; the Windows-only publication steps verify {WINDOWS_RECORDS[key]}: the two must be the same file")
    for a in arts:
        if not isinstance(a, dict):
            bad(f"{name}: an artifact is not an object")
            continue
        label = f"{name}/{a.get('file')}"
        if not (a.get("file") and SAFE_NAME.match(str(a["file"]))):
            bad(f"{label}: no plain file name")
        elif in_channel(name, g, a) and asset_problem(a):
            bad(f"{label}: {asset_problem(a)}")
        if a.get("role") not in ROLES:
            bad(f"{label}: role {a.get('role')!r} is not one of {ROLES}")
        if not HEX64.match(str(a.get("sha256"))) or not (isinstance(a.get("size"), int) and a["size"] > 0):
            bad(f"{label}: no sha256 and size")
        if a.get("build_artifact") in copies_artifacts and a.get("role") not in ("source", "source-index"):
            bad(f"{label}: taken from {a.get('build_artifact')}, the hosted-copies artifact: only role source or source-index may come from it")
        if a.get("build_artifact") in sbom_artifacts and a.get("role") != "sbom":
            bad(f"{label}: taken from {a.get('build_artifact')}, an artifact of {', '.join(SBOM_WORKFLOWS.get(name) or {})}: only role sbom may come from it")
        if ci_artifacts and a.get("build_artifact") not in ci_artifacts:
            bad(f"{label}: build_artifact {a.get('build_artifact')!r} is not an artifact of the group's build runs")
        if a.get("role") == "installer":
            out += installer_problems(label, a, name, commit, records, roots, draft, gh, git, repo)
            if g.get("status") == "released":
                out += post_publication_problems(label, a, g.get("channel"))
    out += _gate().roles_problems(name, g)
    out += _gate().installer_suffix_problems(name, g)
    return out


def on_release(name: str, g: dict, a: dict) -> bool:
    """Is this file one of the GitHub Release? Every file of a github-release group; of a snap group, all but the .snap installers."""
    return g.get("channel") == "github-release" or (name in INSTALLERS_ELSEWHERE and a.get("role") != "installer")


def in_channel(name: str, g: dict, a: dict) -> bool:
    """Is this file one the group's publication stages and publishes? The GitHub Release's files (on_release) or, for an OCI group, every file of the group:
    each is a layer of its GHCR artifact."""
    return on_release(name, g, a) or (name in OCI_GROUPS and g.get("channel") == CHANNELS[name])


def post_publication_problems(label: str, a: dict, channel: str) -> list:
    """A group is released only once each installer was downloaded back from its channel, had the manifest's sha256, and passed a basic operational journey on an
    install of THAT download: post_publication {channel, downloaded_sha256, journey: {workflow, run_id, job, result, installed_sha256} (published-artifacts-acceptance)
    or {record, record_sha256, result, installed_sha256} for a channel that workflow does not reach (the Snap Store revision, the App Store)}. installed_sha256 is the
    file the journey installed, and must be the manifest's sha256."""
    pp = a.get("post_publication") if isinstance(a.get("post_publication"), dict) else None
    if pp is None:
        return [f"{label}: released, but there is no post-publication record (download from {channel}, sha256, operational journey on that download)"]
    out = []
    if pp.get("channel") != channel:
        out.append(f"{label}: the post-publication download is from {pp.get('channel')!r}, not the group's channel {channel}")
    if pp.get("downloaded_sha256") != a.get("sha256"):
        out.append(f"{label}: the file downloaded from {channel} has sha256 {str(pp.get('downloaded_sha256'))[:12]}, the manifest {str(a.get('sha256'))[:12]}")
    j = pp.get("journey") if isinstance(pp.get("journey"), dict) else {}
    by_run = j.get("workflow") == POST_PUBLICATION_WORKFLOW and re.fullmatch(r"[0-9]+", str(j.get("run_id", ""))) and j.get("job")
    by_record = j.get("record") and HEX64.match(str(j.get("record_sha256")))
    if not (by_run or by_record) or j.get("result") != "pass" or j.get("installed_sha256") != a.get("sha256"):
        out.append(f"{label}: no passed operational journey on an install of the downloaded file (journey: {POST_PUBLICATION_WORKFLOW} run and job, or a record; "
                   f"installed_sha256 = the manifest's; result pass)")
    return out


def validate(doc: dict, groups=None, repo=None, evidence=(), draft=False, freeze=None, files=None, tag=None, refs=PUBLISHED_REFS,
             third_party_report=None, third_party=False) -> dict:
    problems = []
    if not re.fullmatch(r"[A-Za-z0-9._-]+", str(doc.get("release_tag") or "")):
        problems.append("no release_tag")
    elif tag is not None and doc["release_tag"] != tag:
        problems.append(f"the manifest is of {doc['release_tag']}, this publication of {tag}")
    git = Git(repo, refs)
    if freeze is None:
        problems.append("no freeze.json given (--freeze): each group is published from the commit it was frozen at")
    gs = doc.get("groups")
    if not isinstance(gs, dict) or not gs:
        raise Refused("the manifest names no groups")
    unknown = sorted(set(gs) - set(GROUPS))
    if unknown:
        problems.append(f"unknown groups {unknown}")
    wanted = list(groups) if groups else [n for n, g in gs.items() if n in GROUPS and (g or {}).get("status") != "pending"]
    roots = ([str(repo)] if repo else []) + [str(e) for e in evidence]
    variants_of = platform_variants(Path(repo) if repo else REPO_ROOT)
    for name in wanted:
        g = gs.get(name)
        if not isinstance(g, dict):
            problems.append(f"{name}: not in the manifest")
            continue
        if g.get("status") not in STATUSES:
            problems.append(f"{name}: status {g.get('status')!r}")
        if groups and g.get("status") != "qualified":
            problems.append(f"{name}: status {g.get('status')!r}: only a qualified group is published")
        if g.get("status") == "pending":
            continue
        problems += group_problems(name, g, repo, roots, draft, freeze or {}, variants_of, git)
    problems += name_problems(gs)
    if files is not None:
        problems += file_problems(doc, wanted, Path(files))
        problems += source_problems(doc, wanted, Path(files), third_party_report, third_party=third_party)
    commits: dict = {}
    for name, g in gs.items():
        if isinstance(g, dict) and g.get("status") != "pending":
            commits.setdefault(str((g.get("source") or {}).get("commit")), []).append(name)
    return {"problems": problems, "groups": wanted, "commits": commits}


def shared_source(entries: list) -> bool:
    """Several manifest entries under one release name are one file: Ubuntu source files the AppImage and snap groups both need, in different groups,
    role source each, with the same sha256 and size."""
    groups = [n for n, _ in entries]
    return (len(set(groups)) == len(groups) and all(a.get("role") == "source" for _, a in entries)
            and len({(a.get("sha256"), a.get("size")) for _, a in entries}) == 1)


def name_problems(gs: dict) -> list:
    by_name: dict = {}
    for n, g in gs.items():
        if isinstance(g, dict):
            for a in g.get("artifacts") or []:
                if isinstance(a, dict) and on_release(n, g, a):
                    by_name.setdefault(asset_name(a), []).append((n, a))
    dup = sorted(k for k, v in by_name.items() if len(v) > 1 and not shared_source(v))
    return [f"two files would have the same name on the release: {dup}"] if dup else []


def source_problems(doc: dict, groups: list, directory: Path, third_party_report=None, http=None, third_party: bool = False) -> list:
    """Source availability, exact versions and notices (owner ruling 2026-12-25), on the files to be published: every staged installer is opened and its
    Licenses folder checked (SOURCE-OFFER.md naming the group's commit, THIRD_PARTY_NOTICES.txt, nothing in NOTICES_MISSING.json); with third_party
    (opt-in this release: --third-party-check; required from the next release, THIRD_PARTY_CHECK_REQUIRED), every third-party component its SOURCE-OFFER.md
    names has its source at the exact version where the offer says (anonymous registry checks; JSON report to third_party_report), every copyleft
    component's hosted exact-source copy is among the groups' staged source files, and every Microsoft redistributable has its exact version and its
    notice; an AppImage or snap group's inventories, source index and source files are checked against each other and against its installers, and any
    other group's source index (its hosted copies) against its source files (scripts/release/source_gate.py)."""
    gate, out, offers, notices = _gate(), [], {}, {}
    third_party = third_party or THIRD_PARTY_CHECK_REQUIRED
    hosted = set()
    for n in groups:
        g = doc["groups"].get(n) or {}
        if not isinstance(g, dict) or g.get("status") == "pending":
            continue
        commit = str((g.get("source") or {}).get("commit"))
        for a in g.get("artifacts") or []:
            if isinstance(a, dict) and a.get("role") == "installer" and n not in INSTALLERS_ELSEWHERE:
                p = directory / asset_name(a)
                out += gate.licences_problems(p, commit) if p.is_file() else [f"{n}/{asset_name(a)}: not staged, so its source offer and notices cannot be checked"]
                if p.is_file() and third_party:
                    offers[f"{n}/{asset_name(a)}"], notices[f"{n}/{asset_name(a)}"] = gate.licences_texts(p)
            elif isinstance(a, dict) and a.get("role") == "source" and HEX64.match(str(a.get("sha256"))):
                hosted.add(a["sha256"])       # file_problems has checked the staged bytes against this sha256
        out += gate.bundle_problems(n, g, directory)
        out += gate.copies_problems(n, g, directory)
    if third_party:
        out += gate.third_party_problems(offers, Path(third_party_report) if third_party_report else None, http, hosted_assets=hosted, notices=notices)
    return out


def _release_state():
    """packaging/release_state.py (owner decision D1): what it counts as an installer or as signing evidence."""
    if "release_state" not in sys.modules:
        import importlib.util
        spec = importlib.util.spec_from_file_location("release_state", REPO_ROOT / "packaging" / "release_state.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["release_state"] = mod
        spec.loader.exec_module(mod)
    return sys.modules["release_state"]


def staged_installers(doc: dict, groups: list, directory: Path) -> tuple:
    """(paths, problems) for Gate 6: the staged files the manifest lists with role installer for these groups (the files whose release state is read).
    Any other staged file that is an installer by its name (release_state.is_installer_name, or an about.json) or by its bytes (privacy_scan
    installer_by_content) is a problem: it would be published without the installer's gates. With no installer staged (a snap-only run: its
    inventories and sources), signing evidence is a problem too: Gate 6 checks evidence only next to the installers it belongs to."""
    rs, privacy = _release_state(), _gate().PRIVACY
    listed = {asset_name(a) for n in groups for a in (doc["groups"].get(n) or {}).get("artifacts") or []
              if isinstance(a, dict) and a.get("role") == "installer" and in_channel(n, doc["groups"][n], a)}
    paths, out = [], []
    for p in sorted(directory.iterdir()) if directory.is_dir() else []:
        if not p.is_file() or p.is_symlink():
            continue
        if p.name in listed:
            paths.append(str(p))
        elif rs.is_installer_name(p.name) or p.name == "about.json" or privacy.installer_by_content(p):
            out.append(f"{p.name}: an installer (by its name or its bytes) that the manifest does not list with role installer for {', '.join(groups)}")
    if not paths:
        out += [f"{p.name}: signing evidence, but no installer is staged" for p in sorted(directory.iterdir()) if rs.is_evidence_name(p.name)]
    return paths, out


def file_problems(doc: dict, groups: list, directory: Path) -> list:
    """The directory holds exactly the files of these groups, under their release names, with the manifest's sha256 and size (and the groups' manifest slices).
    A snap group's .snap installers are not among them: they go to the Snap Store."""
    want = {asset_name(a): a for n in groups for a in (doc["groups"].get(n) or {}).get("artifacts") or [] if in_channel(n, doc["groups"][n], a)}
    slices = {f"release-manifest.{n}.json" for n in groups}
    have = {p.name: p for p in directory.iterdir()} if directory.is_dir() else {}
    out = [f"{n}: not among the files to be published" for n in sorted(set(want) - set(have))]
    out += [f"{n}: a file the manifest does not name (every published file needs its provenance)" for n in sorted(set(have) - set(want) - slices)]
    for n in sorted(set(want) & set(have)):
        p = have[n]
        if not p.is_file() or p.is_symlink():
            out.append(f"{n}: not a regular file")
        elif p.stat().st_size != want[n]["size"] or sha256_file(p) != want[n]["sha256"]:
            out.append(f"{n}: sha256 or size differs from the manifest")
    return out


# ── the publication steps ────────────────────────────────────────────────────────────────────────────────────────────────────────────

def sources(doc: dict, groups: list) -> list:
    """(group, workflow, run id, CI artifact) of every file to fetch; a group release-publish cannot fetch is refused here."""
    out = []
    if any(n in OCI_GROUPS for n in groups) and not all(n in OCI_GROUPS for n in groups):
        raise Refused(f"{', '.join(groups)}: an OCI group ({', '.join(OCI_GROUPS)}) is fetched for its own publication, never with a GitHub Release group")
    for n in groups:
        if n not in WORKFLOW_PUBLISHABLE and n not in OCI_GROUPS:
            raise Refused(f"{n}: not published by the workflow ({'the notarized dmg is staged by hand' if n == 'macos-dmg' else 'distributed through ' + CHANNELS[n]})")
        g = doc["groups"][n]
        runs = {art: (b["workflow"], str(b["run_id"])) for b in g["build"] if "workflow" in b for art in b["artifacts"]}
        mine = [(n, *runs[art], art) for art in sorted({a["build_artifact"] for a in g["artifacts"] if in_channel(n, g, a)})]
        if n == "windows" and not any(wf == WINDOWS_SIGNING_WORKFLOW for _, wf, _, _ in mine):
            raise Refused("windows: the signed installers come from a windows-signing-r0prime.yml run")
        if n != "windows" and any(wf == WINDOWS_SIGNING_WORKFLOW for _, wf, _, _ in mine):
            raise Refused(f"{n}: takes files from a Windows signing run")
        if n == "windows-arm64" and not any(wf == WINDOWS_ARM64_SIGNING_WORKFLOW for _, wf, _, _ in mine):
            raise Refused("windows-arm64: the signed installers come from a windows-signing-r0prime-arm64.yml run")
        if n != "windows-arm64" and any(wf == WINDOWS_ARM64_SIGNING_WORKFLOW for _, wf, _, _ in mine):
            raise Refused(f"{n}: takes files from a Windows arm64 signing run")
        out += mine
    seen: dict = {}
    for _, _, run, art in out:
        if seen.setdefault(art, run) != run:
            raise Refused(f"two runs give an artifact called {art}: the download of one would hide the other")
    return out


def sbom_commit(path: Path):
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None
    if not isinstance(doc, dict) or doc.get("bomFormat") != "CycloneDX" or not doc.get("components"):
        return None
    for pr in ((doc.get("metadata") or {}).get("component") or {}).get("properties") or []:
        if pr.get("name") == "redevops:source-commit":
            return pr.get("value")
    return None


def release_state_problem(path: Path, channel: str):
    """Why this installer may not go to `channel` by the release state its About record states (packaging/release_state.py, owner decision D1: a prerelease takes
    only a release candidate, a release only a release, and a private candidate goes to no public channel); None: it may."""
    spec = importlib.util.spec_from_file_location("_release_manifest_release_state", REPO_ROOT / "packaging" / "release_state.py")
    rs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rs)
    if channel not in rs.CHANNELS:
        return f"unknown channel {channel!r}"
    try:
        return rs.channel_problem(rs.state_of(path), channel)
    except rs.Refused as r:
        return f"its release state cannot be read ({r})"


def evidence_problem(path: Path, signed_group: bool = True):
    """Signing evidence goes to a public channel only when it records distribution-mode signing and not private-candidate signing (packaging/release_state.py)."""
    spec = importlib.util.spec_from_file_location("_release_manifest_release_state", REPO_ROOT / "packaging" / "release_state.py")
    rs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rs)
    data = path.read_bytes()
    if not signed_group:                       # a group of unsigned installers (deb, AppImage): its evidence only must not claim private signing
        return "records private-candidate signing (signed without --distribution)" if rs.PRIVATE_SIGNING.search(data) else None
    return rs.signing_evidence_problem(data)


def _platform_problems(installers: list, evidence: list) -> list:
    spec = importlib.util.spec_from_file_location("_release_manifest_release_state", REPO_ROOT / "packaging" / "release_state.py")
    rs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rs)
    return rs.platform_evidence_problems(installers, evidence)


def stage(doc: dict, groups: list, src: Path, into: Path, channel: str | None = None) -> list:
    """Copy each file of these groups from the downloaded CI artifacts (src/<artifact>/...) to into/<release name>, refusing a file that is missing, found twice or
    differs from the manifest, and an SBOM of another commit; add each group's slice of the manifest (release-manifest.<group>.json). With `channel` (the command
    always gives one), an installer whose release state is not the one that channel takes is refused too, and so is signing evidence that
    records private-candidate signing."""
    oci = [n for n in groups if n in OCI_GROUPS]
    if (channel == "ghcr") != bool(oci) or (oci and len(oci) != len(groups)):
        raise Refused(f"channel {channel} and groups {', '.join(groups)}: an OCI group ({', '.join(OCI_GROUPS)}) is staged only for channel ghcr, alone, and channel ghcr "
                      f"stages only an OCI group")
    if into.exists() and any(into.iterdir()):
        raise Refused(f"{into.name} is not empty")
    into.mkdir(parents=True, exist_ok=True)
    staged, shared = [], {}
    evidence_seen: dict = {}
    for n in groups:
        g = doc["groups"][n]
        for a in g["artifacts"]:
            if not in_channel(n, g, a):
                continue                                         # a .snap goes to the Snap Store, not to the GitHub Release
            if asset_problem(a):
                raise Refused(f"{n}/{a['file']}: {asset_problem(a)}")
            base = src / a["build_artifact"]
            found = [p for p in base.rglob("*") if p.name == a["file"] and p.is_file() and not p.is_symlink()] if base.is_dir() else []
            if len(found) != 1:
                raise Refused(f"{n}/{a['file']}: found {len(found)} times in the CI artifact {a['build_artifact']}")
            if found[0].stat().st_size != a["size"] or sha256_file(found[0]) != a["sha256"]:
                raise Refused(f"{n}/{a['file']}: the downloaded file is not the one the manifest names (sha256 or size)")
            if a["role"] == "sbom" and sbom_commit(found[0]) != g["source"]["commit"]:
                raise Refused(f"{n}/{a['file']}: not a CycloneDX SBOM of the group's commit")
            if channel is not None and a["role"] in ("installer", "evidence"):
                signed = any(str(x.get("file", "")).lower().endswith((".dmg", ".pkg", ".msi", ".msix", ".appx", ".exe"))
                             for x in g["artifacts"] if x.get("role") == "installer")
                problem = release_state_problem(found[0], channel) if a["role"] == "installer" else evidence_problem(found[0], signed)
                if a["role"] == "evidence":
                    evidence_seen.setdefault(n, []).append(found[0].read_bytes())
                if problem:
                    shutil.rmtree(into, ignore_errors=True)
                    raise Refused(f"{n}/{a['file']}: release state: {problem}")
            dest = into / asset_name(a)
            if dest.exists():
                if a["role"] == "source" and dest.name in shared and shared[dest.name] == (a["sha256"], a["size"]):
                    continue                                     # the same source file, needed by another group of this publication: staged once
                raise Refused(f"{dest.name}: two files of this publication have that name")
            if a["role"] == "source":
                shared[dest.name] = (a["sha256"], a["size"])
            shutil.copyfile(found[0], dest)
            staged.append(dest.name)
        if channel is not None:                # each signed installer needs evidence of its own platform's distribution-mode signing run
            problems = _platform_problems([a["file"] for a in g["artifacts"] if a["role"] == "installer"], evidence_seen.get(n, []))
            if problems:
                shutil.rmtree(into, ignore_errors=True)
                raise Refused(f"{n}: release state: {problems[0]}")
        name = f"release-manifest.{n}.json"
        piece = {"schema": SCHEMA, "release_tag": doc["release_tag"], "product": doc.get("product"), "groups": {n: g}}
        (into / name).write_text(json.dumps(piece, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        staged.append(name)
    return staged


def verify_records(doc: dict, groups: list, staged: Path, repo: Path, pubkey: Path) -> list:
    """Each group's owner-signed chain, by the same tool the signing workflows use: the post-sign record (signature, group, commit and tree, every staged installer's sha256)
    and the release-scope report made on that record. Returns the failures."""
    tool = REPO_ROOT / "packaging" / "signing" / "presign_record.py"        # the verifier beside this script (in the workflow: the same checkout as --repo)
    failures = []
    for n in groups:
        if n not in GITHUB_GROUPS:
            print(f"{n}: no installer of this group is published here (its installers go to {CHANNELS[n]}): no owner-signed GitHub record to verify")
            continue
        g = doc["groups"][n]
        commit, tree = g["source"]["commit"], g["source"]["tree"]
        post, report = g["records"]["postsign"], g["records"]["release_gate_report"]
        bad = [r["path"] for r in (post, report) if open_ref(r["path"], [str(repo)]) is None or sha256_file(repo / r["path"]) != r["sha256"]]
        if bad:
            failures += [f"{n}: {p} is not the record the manifest names" for p in bad]
            continue
        files = []
        for a in g["artifacts"]:
            if a["role"] == "installer":
                files += ["--file", f"{a['variant']}={staged / asset_name(a)}", "--require-variant", a["variant"]]
        verify = [sys.executable, "-I", str(tool), "verify", "--record", str(repo / post["path"]), "--sig", str(repo / post["path"]) + ".sig", "--pubkey", str(pubkey),
                  "--repo", str(repo), "--commit", commit, "--tree", tree, "--stage", "postsign", "--group", n, *files]
        check = [sys.executable, "-I", str(tool), "gate-report-check", "--report", str(repo / report["path"]), "--sig", str(repo / report["path"]) + ".sig",
                 "--pubkey", str(pubkey), "--record", str(repo / post["path"]), "--repo", str(repo), "--commit", commit]
        for cmd in (verify, check):
            r = subprocess.run(cmd, capture_output=True, text=True)
            sys.stdout.write(r.stdout)
            sys.stderr.write(r.stderr)
            if r.returncode != 0:
                failures.append(f"{n}: presign_record.py {cmd[3]} refused")
    return failures


# ── an OCI group (windows-arm64 on GHCR, oci-desktop-release.yml) ──────────────────────────────────────────────────────────────────────

def _presign_record():
    """packaging/signing/presign_record.py, for the names of the arm64 Store-track rows (read only: the module is bound by the owner's records)."""
    if "_rm_presign_record" not in sys.modules:
        sys.path.insert(0, str(REPO_ROOT / "packaging" / "signing"))
        spec = importlib.util.spec_from_file_location("_rm_presign_record", REPO_ROOT / "packaging" / "signing" / "presign_record.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["_rm_presign_record"] = mod
        spec.loader.exec_module(mod)
    return sys.modules["_rm_presign_record"]


def _oci_version(doc: dict) -> str:
    version = str((doc.get("product") or {}).get("version") or "")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise Refused(f"product.version {version!r} is not a plain version (MAJOR.MINOR.PATCH): it names the GHCR tags")
    return version


def oci_tags(doc: dict, group: str) -> tuple:
    """(<product version>-<group>, <product version>-manifest): the GHCR tags of an OCI group and of the release's signed manifest."""
    if group not in OCI_GROUPS or group not in (doc.get("groups") or {}):
        raise Refused(f"{group}: not an OCI group of this manifest ({', '.join(OCI_GROUPS)})")
    version = _oci_version(doc)
    return f"{version}-{group}", f"{version}-manifest"


def oci_all_tags(doc: dict) -> list:
    """Every GHCR tag of the desktop set: <product version>-<platform> for each of OCI_PLATFORM_TAGS, then <product version>-manifest."""
    version = _oci_version(doc)
    return [f"{version}-{p}" for p in OCI_PLATFORM_TAGS] + [f"{version}-manifest"]


def oci_problems(doc: dict, group: str, staged: Path, signed_manifest, store_track) -> list:
    """Before an OCI group is pushed: it is qualified and of channel ghcr; the staged files are exactly the manifest's (file_problems); the owner-signed release-manifest.json
    (schema /1, its signature verified before this by verify_signed.py sshsig) names this group's commit and, under ghcr_artifacts, exactly these installers with
    their sha256 and size; and, for windows-arm64, the signing run's Store-track results have every row of presign_record.ARM64_STORE_TRACK passed, each once."""
    out = []
    g = (doc.get("groups") or {}).get(group)
    if group not in OCI_GROUPS or not isinstance(g, dict):
        return [f"{group}: not an OCI group of this manifest ({', '.join(OCI_GROUPS)})"]
    if g.get("status") != "qualified" or g.get("channel") != CHANNELS[group]:
        out.append(f"{group}: status {g.get('status')!r}, channel {g.get('channel')!r}: only a qualified group of channel {CHANNELS[group]} is pushed")
    out += file_problems(doc, [group], staged)
    installers = {str(a.get("file")): (a.get("sha256"), a.get("size")) for a in g.get("artifacts") or [] if isinstance(a, dict) and a.get("role") == "installer"}
    if not isinstance(signed_manifest, dict) or signed_manifest.get("schema") != "redevops.release-manifest/1":
        out.append("the signed release-manifest.json is not schema redevops.release-manifest/1")
        signed_manifest = {}
    if signed_manifest.get("release_commit") != (g.get("source") or {}).get("commit"):
        out.append(f"the signed release-manifest.json is of {str(signed_manifest.get('release_commit'))[:12]}, the {group} group of {str((g.get('source') or {}).get('commit'))[:12]}")
    listed = (signed_manifest.get(SIGNED_MANIFEST_OCI_KEY) or {}).get(group)
    named = {str(f.get("name")): (f.get("sha256"), f.get("size")) for f in listed or [] if isinstance(f, dict)}
    if not listed or len(named) != len(listed) or named != installers:
        out.append(f"the signed release-manifest.json names under {SIGNED_MANIFEST_OCI_KEY}.{group} {sorted(named) or 'nothing'}; the {group} group's installers are "
                   f"{sorted(installers)} (each with the manifest's sha256 and size)")
    for p in (signed_manifest.get("platforms") or {}).values():
        clash = sorted(str(f.get("name")) for f in p if isinstance(f, dict) and (f.get("sha256"), f.get("size")) in set(installers.values()))
        if clash:
            out.append(f"the signed release-manifest.json lists {clash} under platforms: a file of an OCI group is never one of the GitHub Release")
    if group == "windows-arm64":
        rows = (store_track or {}).get("results") if isinstance(store_track, dict) else None
        names = [str(r.get("check")) for r in rows or [] if isinstance(r, dict)]
        want = list(_presign_record().ARM64_STORE_TRACK)
        if (store_track or {}).get("arch") != "arm64" or sorted(names) != sorted(want) or any(r.get("status") != "pass" for r in rows or []):
            out.append(f"the signing run's Store-track results are not exactly the {len(want)} rows of presign_record.ARM64_STORE_TRACK, each passed (a Store upload, and this "
                       f"publication, take the signed installers only from such a run)")
    return out


def copies_only(group: str, workflow: str, artifacts) -> bool:
    """Does this build entry take only the hosted-copies artifact the group may take from that workflow (COPIES_WORKFLOWS)?"""
    allowed = (COPIES_WORKFLOWS.get(group) or {}).get(workflow) or ()
    arts = [artifacts] if isinstance(artifacts, str) else list(artifacts or [])
    return bool(arts) and all(x in allowed for x in arts)


def sbom_only(group: str, workflow: str, artifacts) -> bool:
    """Does this build entry take only the artifact the group may take its SBOM from in that workflow (SBOM_WORKFLOWS)?"""
    allowed = (SBOM_WORKFLOWS.get(group) or {}).get(workflow) or ()
    arts = [artifacts] if isinstance(artifacts, str) else list(artifacts or [])
    return bool(arts) and all(x in allowed for x in arts)


def run_problems(group: str, workflow: str, run_id: str, run: dict, pin: str, signing_run_id: str, git: Git, artifact: str = "", arm64_signing_run_id: str = "") -> list:
    """Is this GitHub Actions run (gh api repos/R/actions/runs/ID) the build the manifest names? A completed, successful push or workflow_dispatch run of an allowed
    workflow. The Windows signing run is the one the person named, on release/0.6.0, and so is the Windows arm64 signing run (arm64_signing_run_id, group windows-arm64 only).
    Any other run ran on main or release/0.6.0 (the Actions cache is scoped to the branch, so a run on an unprotected branch can restore what that branch saved), built the
    group's frozen commit, and that commit is reachable from a reviewed branch."""
    out = []
    if not isinstance(run, dict):
        return ["the run could not be read"]
    if str(run.get("id")) != str(run_id):
        out.append(f"the run read is {run.get('id')}, not {run_id}")
    if (run.get("status"), run.get("conclusion")) != ("completed", "success"):
        out.append(f"run {run_id} is {run.get('status')}/{run.get('conclusion')}, not completed/success")
    side = copies_only(group, workflow, artifact) or sbom_only(group, workflow, artifact)
    if (workflow not in BUILD_WORKFLOWS.get(group, ()) and not side) or run.get("path") != f".github/workflows/{workflow}":
        out.append(f"run {run_id} is of {run.get('path')}; the {group} group's files come from {BUILD_WORKFLOWS.get(group)}")
    if run.get("event") not in RUN_EVENTS:
        out.append(f"run {run_id} was triggered by {run.get('event')}: only {', '.join(RUN_EVENTS)} runs build a commit of a branch (a pull_request run builds a merge commit)")
    if workflow == WINDOWS_SIGNING_WORKFLOW:
        if not (group == "windows" and str(run_id) == str(signing_run_id) and run.get("head_branch") == "release/0.6.0"):
            out.append(f"the signed Windows installers come from the named signing run on release/0.6.0 ({signing_run_id or 'none named'}), not run {run_id} on {run.get('head_branch')}")
    elif workflow == WINDOWS_ARM64_SIGNING_WORKFLOW:
        if not (group == "windows-arm64" and str(run_id) == str(arm64_signing_run_id) and run.get("head_branch") == "release/0.6.0"):
            out.append(f"the signed Windows arm64 installers come from the named arm64 signing run on release/0.6.0 ({arm64_signing_run_id or 'none named'}), "
                       f"not run {run_id} on {run.get('head_branch')}")
    else:
        if not RUN_BRANCH.match(str(run.get("head_branch"))):
            out.append(f"run {run_id} ran on {run.get('head_branch')}: a build counts only from main or release/0.6.0 (the Actions cache is per branch: an unprotected branch can "
                       f"restore a cache it saved, whatever commit it builds)")
        if run.get("head_sha") != pin:
            out.append(f"run {run_id} built {str(run.get('head_sha'))[:12]}; the {group} group is frozen at {str(pin)[:12]}")
        elif not git.published(pin):
            out.append(f"the {group} group's commit {str(pin)[:12]} is not reachable from {git.names()}: the workflow that built it was never reviewed")
    return out


def release_doc(raw: str):
    return json.loads(raw) if raw.strip() else None


def already_published(before, doc: dict, groups: list, publish: Path) -> list:
    """The staged files that are already on the release byte for byte: source files (role source) another group published first, under the same name with the
    same sha256 (the release asset's digest). They are not uploaded again and not a replacement; the source gate has counted them present."""
    if before is None:
        return []
    digest = {a.get("name"): str(a.get("digest") or "") for a in before.get("assets") or []}
    sources = {asset_name(a) for n in groups for a in (doc["groups"].get(n) or {}).get("artifacts") or [] if isinstance(a, dict) and a.get("role") == "source"}
    out = []
    for name in sorted(sources & set(digest)):
        p = publish / name
        if p.is_file() and not p.is_symlink() and digest[name] == "sha256:" + sha256_file(p):
            out.append(name)
    return out


def release_of(pages, tag: str):
    """The one release of `tag` in the repository's release list (gh api --paginate --slurp repos/R/releases: a list of pages), draft or not; None when there is
    none. The list is read, not releases/tags/TAG, because that endpoint never returns a draft (a github-release publication is a draft until the owner makes it
    public). Two releases of the tag (a draft beside another release, which GitHub allows) are refused: which one a later command acts on is not certain."""
    if not isinstance(pages, list) or not all(isinstance(p, list) for p in pages):
        raise Refused("the release list is not a list of pages (gh api --paginate --slurp)")
    found = [r for p in pages for r in p if isinstance(r, dict) and r.get("tag_name") == tag]
    if len(found) > 1:
        kinds = ", ".join("draft" if r.get("draft") else "prerelease" if r.get("prerelease") else "release" for r in found)
        raise Refused(f"{len(found)} releases have the tag {tag} ({kinds}): which one is meant is not certain; removing the extra one is the owner's decision")
    return found[0] if found else None


def page_problem(release: dict, channel: str):
    """Is this release page the kind the channel publishes to, and may a group still be added to it? github-prerelease: a published prerelease (unchanged);
    github-release: a draft that is not a prerelease, so nothing is public until every group is on it and the owner publishes it. None: it is."""
    if channel == "github-prerelease":
        if release.get("prerelease") is not True or release.get("draft"):
            return ("the existing release is not a published prerelease: groups are added only to the prerelease this workflow made; anything else is the "
                    "owner's decision")
        return None
    if channel == "github-release":
        if release.get("prerelease") is True:
            return ("the existing release is a prerelease: a release (github-release) is never added to a prerelease page, one page carries one release state; "
                    "anything else is the owner's decision")
        if release.get("draft") is not True:
            return ("the existing release is no longer a draft: a release is made public by the owner once every group is on it, and nothing is added to it "
                    "afterwards by this workflow; anything else is the owner's decision")
        return None
    return f"unknown channel {channel!r} (known: {', '.join(RELEASE_CHANNELS)})"


def draft_problems(doc: dict, release) -> list:
    """Before the owner publishes a github-release draft (outside release-publish): the page is a draft that is not a prerelease, of the manifest's tag, and every
    file of every group of the manifest that goes to the GitHub Release (on_release: each github-release group's files, the hand-staged dmg's included, and a snap
    group's source files) is on it under its release name with the manifest's sha256, so the release is not made public before every GitHub group is on it.
    It reads the release states of nothing: packaging/release_state.py check does (SIGNING-PROCEDURE-R0PRIME.md 3.2)."""
    if not isinstance(release, dict):
        return ["there is no release of this tag (release-json printed nothing)"]
    out = []
    if release.get("tag_name") != doc.get("release_tag"):
        out.append(f"the release is of {release.get('tag_name')!r}, the manifest of {doc.get('release_tag')!r}")
    if release.get("draft") is not True or release.get("prerelease") is True:
        out.append("the release is not a draft that is not a prerelease: only a github-release draft is checked before the owner publishes it")
    digest = {a.get("name"): str(a.get("digest") or "") for a in release.get("assets") or [] if isinstance(a, dict)}
    for n in GROUPS:
        g = doc["groups"].get(n)
        if not isinstance(g, dict):
            continue
        for a in g.get("artifacts") or []:
            if not isinstance(a, dict) or not on_release(n, g, a):
                continue
            name = asset_name(a)
            if name not in digest:
                out.append(f"{n}/{name}: not on the draft (every GitHub group is on the release before it is made public)")
            elif digest[name] != f"sha256:{a.get('sha256')}":
                out.append(f"{n}/{name}: on the draft with another sha256 than the manifest's (or with none)")
    return out


def existing_problems(before, publish_names, already=(), channel: str = "github-prerelease") -> list:
    """Before anything is uploaded: a release that exists is still the kind of page the channel publishes to (page_problem: a published prerelease, or for
    github-release a draft that is not a prerelease), and none of its assets has a name of this publication (nothing is replaced), except the source files
    already on it with the same bytes (already_published), which are not uploaded again."""
    if channel not in RELEASE_CHANNELS:
        return [page_problem({}, channel)]
    if before is None:
        return []
    out = []
    problem = page_problem(before, channel)
    if problem:
        out.append(problem)
    clash = sorted(({a.get("name") for a in before.get("assets") or []} & set(publish_names)) - set(already))
    if clash:
        out.append(f"already on the release: {clash}. Nothing published is replaced by this workflow; a replacement is the owner's own decision")
    return out


def published_problems(scanned: list, before, after, notes_text: str, channel: str = "github-prerelease") -> list:
    """After the upload: the new assets are exactly the scanned bytes, every earlier asset is unchanged, the notes are the scanned notes, and it is still a prerelease
    (github-prerelease) or still a draft that is not a prerelease (github-release: nothing of it is public before the owner publishes it)."""
    if channel not in RELEASE_CHANNELS:
        return [page_problem({}, channel)]
    if not isinstance(after, dict):
        return ["the release does not exist after the upload"]
    was = {a["name"]: a.get("digest") for a in (before or {}).get("assets") or []}
    now = {a["name"]: a.get("digest") for a in after.get("assets") or []}
    out = []
    changed = sorted(n for n, d in was.items() if now.get(n) != d)
    if changed:
        out.append(f"earlier assets changed or gone: {changed}")
    public = sorted((now[n] or "missing").removeprefix("sha256:") for n in now if n not in was)
    if public != sorted(scanned):
        out.append("the new public assets are not the scanned files")
    if notes_text.strip() != (after.get("body") or "").replace("\r\n", "\n").strip():
        out.append("the release notes are not the scanned notes")
    if channel == "github-prerelease" and after.get("prerelease") is not True:
        out.append("the release is not marked prerelease")
    if channel == "github-release" and (after.get("draft") is not True or after.get("prerelease") is True):
        out.append("the release is not a draft that is not a prerelease: a github-release publication stays a draft until the owner publishes it")
    return out


def notes(doc: dict, groups: list, published: list, channel: str = "github-prerelease") -> str:
    """The release text, from the manifest alone: what the page is (a release candidate on a prerelease, a release on a release), every group published so far with
    its source commit and build, and, when they were built from more than one commit, a sentence that says so."""
    if channel not in RELEASE_CHANNELS:
        raise Refused(page_problem({}, channel))
    gs = doc["groups"]
    shown = [n for n in GROUPS if n in set(published) | set(groups)]
    product = doc.get("product") or {}
    what = ("Release candidate, for public pre-release testing" if channel == "github-prerelease" else "Release, for production use")
    lines = [f"{product.get('name', 'Agentic Apps R0-prime')} {product.get('version', '')} ({doc['release_tag']}). {what}: "
             f"every installer on this page says so on its first screen and in About. Each platform group below was built, qualified and signed "
             f"on its own; release-manifest.<group>.json names every file's sha256, source commit, build run and qualification records.", "",
             "| Group | Source commit | Built by |", "|---|---|---|"]
    for n in shown:
        g = gs[n]
        built = "; ".join(f"{b['workflow']} run {b['run_id']}" if "workflow" in b else f"local build ({b['local_build']['builder']})" for b in g["build"])
        lines.append(f"| {n} | `{g['source']['commit']}` | {built} |")
    commits: dict = {}
    for n in shown:
        commits.setdefault(gs[n]["source"]["commit"], []).append(n)
    if len(commits) > 1:
        lines += ["", f"Mixed source commits: the groups on this page were built from {len(commits)} commits: " +
                  "; ".join(f"`{c[:12]}` ({', '.join(ns)})" for c, ns in commits.items()) + ". Each group is qualified on its own commit."]
    others = [f"{n} ({gs[n].get('channel')}, {gs[n].get('status')})" for n in GROUPS if n in gs and n not in shown]
    if others:
        lines += ["", "Not on this page: " + ", ".join(others) + "."]
    if "windows" in shown:
        lines += ["", "The Windows installers are signed with Azure Trusted Signing (see EVIDENCE-windows.txt and docs/release/ for distribution-channel status)."]
    return "\n".join(lines) + "\n"


def published_groups(assets_json) -> list:
    """The groups already on the release: one release-manifest.<group>.json asset each."""
    if not assets_json or not Path(assets_json).is_file() or not Path(assets_json).stat().st_size:
        return []
    names = [a.get("name", "") for a in (json.loads(Path(assets_json).read_text(encoding="utf-8")).get("assets") or [])]
    return [m.group(1) for n in names for m in [re.fullmatch(r"release-manifest\.([a-z0-9-]+)\.json", n)] if m]


def small_command(a) -> int:
    if a.cmd == "check-run":
        found = run_problems(a.group, a.workflow, a.run_id, json.loads(Path(a.run_json).read_text(encoding="utf-8")), a.pin, a.signing_run_id, Git(a.repo),
                             a.artifact, a.arm64_signing_run_id)
    elif a.cmd == "existing":
        before, publish = release_doc(Path(a.before).read_text(encoding="utf-8")), Path(a.publish)
        already = []
        if a.manifest:
            doc = load(a.manifest)
            already = already_published(before, doc, parse_groups(a.groups or ""), publish)
        found = existing_problems(before, [p.name for p in publish.iterdir()], already, a.channel)
        if not found and already:
            if not a.set_aside:
                found = [f"{len(already)} source files are already on the release with the same bytes: name --set-aside so they are not uploaded again"]
            else:
                aside = Path(a.set_aside)
                aside.mkdir(parents=True, exist_ok=True)
                for name in already:
                    shutil.move(str(publish / name), str(aside / name))
                    print(f"already on the release with the same sha256, not uploaded again: {name}")
    elif a.cmd == "published-check":
        found = published_problems(Path(a.scanned).read_text(encoding="utf-8").split(), release_doc(Path(a.before).read_text(encoding="utf-8")),
                                   release_doc(Path(a.published).read_text(encoding="utf-8")), Path(a.notes).read_text(encoding="utf-8"), a.channel)
        if found:
            found.append("THE PUBLIC RELEASE IS NOT WHAT WAS SCANNED: tell the owner now; do not announce it")
    elif a.cmd == "draft-check":
        found = draft_problems(load(a.manifest), release_doc(Path(a.release_json).read_text(encoding="utf-8")))
    elif a.cmd == "release-json":
        try:
            release = release_of(json.loads(Path(a.releases).read_text(encoding="utf-8")), a.tag)
        except ValueError:
            raise Refused("the release list cannot be read")
        if release is not None:
            print(json.dumps(release, sort_keys=True))
        return 0
    else:
        git = Git(a.repo)
        blobs = {s: git.blob_sha256(a.commit, s) for s in a.scripts}
        if any(b is None for b in blobs.values()) or not git.published(a.commit):
            print("RELEASE MANIFEST REFUSED: the scripts are not all in that commit, or it is not reachable from a reviewed branch", file=sys.stderr)
            return 1
        print(scripts_digest(blobs))
        return 0
    for p in found:
        print(f"RELEASE {a.cmd.upper()} REFUSED: {p}", file=sys.stderr)
    if not found:
        print(f"{a.cmd}: ok")
    return 1 if found else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate")
    v.add_argument("--manifest", required=True)
    v.add_argument("--groups")
    v.add_argument("--repo")
    v.add_argument("--evidence", action="append", default=[])
    v.add_argument("--freeze", required=True)
    v.add_argument("--files")
    v.add_argument("--draft", action="store_true", help="the owner-signed group records may not exist yet; every other check applies")
    v.add_argument("--tag", help="the tag being published: the manifest must be of it")
    v.add_argument("--third-party-check", action="store_true", help="with --files: also check every third-party source of every installer (opt-in)")
    v.add_argument("--third-party-report", help="with --third-party-check: write the JSON report of every third-party source checked (on refusal too)")
    c = sub.add_parser("check-run", help="is this Actions run (gh api .../actions/runs/ID saved to --run-json) the build the manifest names")
    for k in ("--group", "--workflow", "--run-id", "--run-json", "--repo"):
        c.add_argument(k, required=True)
    c.add_argument("--pin", default="")
    c.add_argument("--signing-run-id", default="")
    c.add_argument("--arm64-signing-run-id", default="", help="group windows-arm64: the windows-signing-r0prime-arm64.yml run the person named")
    c.add_argument("--artifact", default="", help="the CI artifact taken from this run (COPIES_WORKFLOWS, SBOM_WORKFLOWS: the one artifact a group may take from "
                                                     "another workflow)")
    e = sub.add_parser("existing", help="before the upload: the existing release (or an empty file) against the staged files")
    e.add_argument("--before", required=True)
    e.add_argument("--publish", required=True)
    e.add_argument("--manifest", help="with --groups: source files already on the release with the same sha256 are not a replacement")
    e.add_argument("--groups")
    e.add_argument("--set-aside", help="where those already-published source files are moved, so they are not uploaded again")
    e.add_argument("--channel", required=True, choices=RELEASE_CHANNELS, help="github-prerelease: the page must be a published prerelease; github-release: a draft")
    q = sub.add_parser("published-check", help="after the upload: what became public is what was scanned")
    q.add_argument("--channel", required=True, choices=RELEASE_CHANNELS, help="github-prerelease: still a prerelease; github-release: still a draft")
    dc = sub.add_parser("draft-check", help="before the owner publishes a github-release draft: every GitHub Release file of every group is on it")
    dc.add_argument("--manifest", required=True)
    dc.add_argument("--release-json", required=True, help="the draft, as release-json prints it")
    rj = sub.add_parser("release-json", help="the one release of a tag, draft or not, from the paginated release list (nothing when there is none)")
    rj.add_argument("--releases", required=True, help="gh api --paginate --slurp repos/OWNER/REPO/releases")
    rj.add_argument("--tag", required=True)
    for k in ("--scanned", "--before", "--published", "--notes"):
        q.add_argument(k, required=True)
    o = sub.add_parser("oci-check", help="an OCI group's staged files against the owner-signed release-manifest.json and the signing run's Store-track results")
    for k in ("--manifest", "--group", "--staged", "--signed-manifest", "--store-track"):
        o.add_argument(k, required=True)
    ot = sub.add_parser("oci-tag", help="the GHCR tags of an OCI group: <product version>-<group> and <product version>-manifest, on one line")
    for k in ("--manifest", "--group"):
        ot.add_argument(k, required=True)
    ots = sub.add_parser("oci-tags", help="every GHCR tag of the desktop set, one a line")
    ots.add_argument("--manifest", required=True)
    d = sub.add_parser("harness-digest", help="the sha256 a hand-run harness names: of its scripts as committed at --commit")
    d.add_argument("--repo", required=True)
    d.add_argument("--commit", required=True)
    d.add_argument("scripts", nargs="+")
    for name in ("sources", "notes", "stage", "verify-records", "source-check", "verbatim-sources", "installers"):
        p = sub.add_parser(name)
        p.add_argument("--manifest", required=True)
        p.add_argument("--groups", required=True)
        if name == "notes":
            p.add_argument("--published-assets", help="the existing release (release-json), if there is one: its groups are named too")
            p.add_argument("--channel", required=True, choices=RELEASE_CHANNELS, help="what the page is: a prerelease (release candidates) or a release")
        if name == "stage":
            p.add_argument("--from", dest="src", required=True)
            p.add_argument("--into", required=True)
            p.add_argument("--channel", required=True, choices=(*RELEASE_CHANNELS, "ghcr"),
                           help="where the staged files go: each installer must carry the release state that channel takes (packaging/release_state.py); "
                                "ghcr only for an OCI group (windows-arm64), alone")
        if name in ("source-check", "verbatim-sources", "installers"):
            p.add_argument("--files", required=True, help="the files to be published, under their release names")
        if name == "source-check":
            p.add_argument("--third-party-check", action="store_true", help="also check every third-party source of every installer (opt-in)")
            p.add_argument("--third-party-report", help="with --third-party-check: write the JSON report (written on refusal too)")
        if name == "verbatim-sources":
            p.add_argument("--set-aside", help="the directory `existing --set-aside` moved already-published source files to")
        if name == "verify-records":
            p.add_argument("--staged", required=True)
            p.add_argument("--repo", required=True)
            p.add_argument("--pubkey", default=str(REPO_ROOT / "packaging" / "signing" / "release-signing-key.pub"))
    a = ap.parse_args(argv)
    try:
        if a.cmd in ("check-run", "existing", "published-check", "release-json", "draft-check", "harness-digest"):
            return small_command(a)
        doc = load(a.manifest)
        if a.cmd == "oci-tag":
            print(" ".join(oci_tags(doc, a.group)))
            return 0
        if a.cmd == "oci-tags":
            print("\n".join(oci_all_tags(doc)))
            return 0
        if a.cmd == "oci-check":
            def read(path):
                try:
                    return json.loads(Path(path).read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    return None
            found = oci_problems(doc, a.group, Path(a.staged), read(a.signed_manifest), read(a.store_track))
            for f in found:
                print("OCI PUBLICATION REFUSED: " + f, file=sys.stderr)
            if found:
                return 1
            print(f"{a.group}: the staged files are the manifest's, the owner-signed release manifest names exactly its installers, and the Store-track rows passed")
            return 0
        if a.cmd == "validate":
            freeze = json.loads(Path(a.freeze).read_text(encoding="utf-8"))
            res = validate(doc, parse_groups(a.groups) if a.groups else None, Path(a.repo) if a.repo else None, a.evidence, a.draft, freeze, a.files, a.tag,
                           third_party_report=a.third_party_report, third_party=a.third_party_check)
            for p in res["problems"]:
                print("RELEASE MANIFEST REFUSED: " + p, file=sys.stderr)
            if res["problems"]:
                return 1
            print(f"release manifest valid for {', '.join(res['groups'])}" + (f"; mixed source commits: {res['commits']}" if len(res["commits"]) > 1 else ""))
            return 0
        groups = parse_groups(a.groups)
        missing = [n for n in groups if n not in doc["groups"]]
        if missing:
            raise Refused(f"the manifest has no group {missing}")
        if a.cmd == "sources":
            for row in sources(doc, groups):
                print("\t".join(row))
        elif a.cmd == "stage":
            for name in stage(doc, groups, Path(a.src), Path(a.into), a.channel):
                print(name)
        elif a.cmd == "verify-records":
            failures = verify_records(doc, groups, Path(a.staged), Path(a.repo), Path(a.pubkey))
            for f in failures:
                print("GROUP RECORD REFUSED: " + f, file=sys.stderr)
            return 1 if failures else 0
        elif a.cmd == "notes":
            sys.stdout.write(notes(doc, groups, published_groups(a.published_assets), a.channel))
        elif a.cmd == "source-check":
            found = [p for n in groups for p in _gate().installer_suffix_problems(n, doc["groups"][n])] + source_problems(doc, groups, Path(a.files),
                                                                                                                 a.third_party_report, third_party=a.third_party_check)
            for f in found:
                print("SOURCE GATE REFUSED: " + f, file=sys.stderr)
            if found:
                return 1
            print(f"source availability, exact versions and notices: ok for {', '.join(groups)}")
        elif a.cmd == "installers":
            paths, found = staged_installers(doc, groups, Path(a.files))
            for f in found:
                print("GATE 6 REFUSED: " + f, file=sys.stderr)
            if found:
                return 1
            for pth in paths:
                print(pth)
        elif a.cmd == "verbatim-sources":
            names, found = _gate().verbatim_assets(doc, groups, Path(a.files), aside=Path(a.set_aside) if a.set_aside else None)
            for f in found:
                print("VERBATIM SOURCES REFUSED: " + f, file=sys.stderr)
            if found:
                return 1
            for nm in names:
                print(nm)
        return 0
    except Refused as e:
        print(f"RELEASE MANIFEST REFUSED: {e}", file=sys.stderr)
        return 1
    except (KeyError, TypeError, OSError) as e:
        print(f"RELEASE MANIFEST REFUSED: incomplete manifest ({type(e).__name__}: {e})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
