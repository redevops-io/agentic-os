#!/usr/bin/env python3
"""Write the record of a real-build UI audit (redevops.real-build-audit/1) or of a re-test (redevops.audit-retest/1), refusing what the publication gate refuses.

Standard library only; run it with `python3 -I`. The checks are the gate's own: scripts/release/release_manifest.py of this checkout is imported (or the file
--gate names), and its audit_problems, harness_of and harness_problems decide. Only when that file cannot be found does a mirror of those checks run, and
tests/test_ui_audit_harness.py keeps the mirror equal to the gate.

    write_record.py audit  --repo DIR (--installer FILE | --artifact-sha256 HEX) --source-commit C --os-version TEXT --auditor TEXT
                           --real-build true --real-ui true --real-credential-store true --scratch-instance false
                           --findings FINDINGS.json --report audit-reports/<sha256>/<name>.md --name NAME
                           (--harness-commit C [--harness-checkout DIR] | --harness-scripts-commit C (--harness-script PATH ... | --harness-scripts-all))
                           [--root DIR] [--evidence DIR ...] [--manifest M] [--environment TEXT] [--audited-at ISO] [--replace]
    write_record.py retest --repo DIR (--installer FILE | --artifact-sha256 HEX) --audit audits/<sha256>/<name>.json --finding ID --result pass|fail
                           --os-version TEXT --auditor TEXT [--report PATH] [--notes TEXT] [harness options] [--root DIR] [--evidence DIR ...]
                           [--update-audit --status fixed-in-this-artifact|harness-defect] [--replace]

Where things go (paths relative to --root, which defaults to --repo; publication runs `validate --repo .` with no evidence root, so for publication
--root is the repository and every file below is committed):
    audits/<installer sha256>/<name>.json         the audit record. The gate reads EVERY file of that directory as an audit: nothing else may be there.
    audit-reports/<installer sha256>/<name>.md    the report (recommended place; anywhere under --root except audits/ is accepted by the gate).
    audit-retests/<installer sha256>/<audit name>.<finding id>.json   a re-test record (never under audits/: it is not an audit).

FINDINGS.json is a list of findings, or {"findings": [...], "harness_defects": [...]}. A finding is {"id", "severity" (blocker|major|minor|cosmetic),
"status" (default "open"), "evidence", "title", ...}; extra keys are kept. Harness defects are not product findings: they are copied to the record
as "harness_defects" and not counted. A Blocker or Major passes only with status fixed-in-this-artifact or harness-defect and a passed re-test record
of this installer as its evidence. An audit with such a finding open is refused, so record the re-test first (a re-test names the audit's path,
which the audit does not need to exist for) and give its {path, sha256} to the finding; retest --update-audit sets the status and evidence of a
finding in an audit that is already written.

On success the manifest reference is printed: {"kind": "real-build-audit", "path": ..., "sha256": ..., "harness": ...}.
Exit status: 0 written; 1 refused (nothing written); 2 usage.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHECKOUT = HERE.parents[2]
GATE_PATH = CHECKOUT / "scripts" / "release" / "release_manifest.py"
HARNESS_DIR = "packaging/acceptance/ui_audit/"
REPORTS_DIR = "audit-reports"
RETESTS_DIR = "audit-retests"
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
BOOL = {"true": True, "false": False}


class Refused(Exception):
    pass


# ── the gate's checks, mirrored for a checkout without scripts/release/release_manifest.py (kept equal by tests/test_ui_audit_harness.py) ─────────────

def _mirror():
    m = types.SimpleNamespace()
    m.AUDIT_SCHEMA, m.RETEST_SCHEMA, m.AUDITS_DIR = "redevops.real-build-audit/1", "redevops.audit-retest/1", "audits"
    m.SEVERITIES, m.BLOCKING_SEVERITIES = ("blocker", "major", "minor", "cosmetic"), ("blocker", "major")
    m.FIXED = "fixed-in-this-artifact"
    m.CLEARED = (m.FIXED, "harness-defect")
    m.HEX64, m.HEX40 = re.compile(r"^[0-9a-f]{64}$"), re.compile(r"^[0-9a-f]{40}$")
    m.PUBLISHED_REFS = ("refs/remotes/origin/main", "refs/remotes/origin/release/0.6.0")
    m.HARNESS_SCRIPT_DIRS = ("packaging/acceptance/integrated_journey/", "packaging/acceptance/functional_pack/", "packaging/acceptance/ui_audit/")
    m.HARNESS_SCRIPT_FILES = re.compile(r"^packaging/acceptance/[a-z0-9_]+_ui\.mjs$")
    m.HARNESS_SCRIPT_HELPERS = ("packaging/acceptance/waits.mjs", "packaging/acceptance/sqlite_busy.mjs", "packaging/acceptance/ui_workflow.mjs")
    m.Refused = Refused

    class Git:
        def __init__(self, repo, refs=m.PUBLISHED_REFS):
            self.repo, self.refs, self._pub = (Path(repo) if repo else None), tuple(refs), {}

        def _run(self, *args, binary=False):
            if self.repo is None:
                return None
            try:
                r = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, timeout=60)
            except (OSError, subprocess.TimeoutExpired):
                return None
            return (r.stdout if binary else r.stdout.decode().strip()) if r.returncode == 0 else None

        def tree(self, commit):
            return self._run("rev-parse", f"{commit}^{{tree}}") if m.HEX40.match(str(commit)) else None

        def published(self, commit):
            if not m.HEX40.match(str(commit)) or self.repo is None:
                return False
            if commit not in self._pub:
                is_commit = self._run("cat-file", "-t", commit) == "commit"
                self._pub[commit] = is_commit and any(self._run("merge-base", "--is-ancestor", commit, ref) is not None for ref in self.refs)
            return self._pub[commit]

        def names(self):
            return ", ".join(r.removeprefix("refs/remotes/") for r in self.refs)

        def blob_sha256(self, commit, path):
            if not m.HEX40.match(str(commit)):
                return None
            listing = self._run("ls-tree", "-z", "--full-tree", commit, "--", path, binary=True)
            entries = [e for e in (listing or b"").split(b"\0") if e]
            if len(entries) != 1:
                return None
            meta, _, name = entries[0].partition(b"\t")
            mode, kind, oid = (meta.decode().split() + ["", "", ""])[:3]
            if name.decode() != path or kind != "blob" or mode not in ("100644", "100755") or not m.HEX40.match(oid):
                return None
            blob = self._run("cat-file", "blob", oid, binary=True)
            return hashlib.sha256(blob).hexdigest() if blob is not None else None

    m.Git = Git

    def scripts_digest(blobs):
        return hashlib.sha256("".join(f"{blobs[p]}  {p}\n" for p in sorted(blobs)).encode()).hexdigest()

    def sha256_file(path):
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        return h.hexdigest()

    def open_ref(path, roots):
        p = Path(path)
        if not path or p.is_absolute() or ".." in p.parts:
            raise Refused(f"record path {path!r} must be relative, inside the repository or an evidence root")
        for root in roots:
            if root and (Path(root) / p).is_file():
                return Path(root) / p
        return None

    def opened_problems(what, path, digest, roots):
        if not m.HEX64.match(str(digest)):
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

    def retest_problems(finding, sha, roots, where=""):
        ev = finding.get("evidence") if isinstance(finding.get("evidence"), dict) else {}
        out = opened_problems("re-test record", ev.get("path"), ev.get("sha256"), roots)
        if out:
            return out
        try:
            rec = json.loads(open_ref(str(ev["path"]), roots).read_text(encoding="utf-8"))
        except ValueError:
            return ["the re-test record is not JSON"]
        if not isinstance(rec, dict) or rec.get("schema") != m.RETEST_SCHEMA:
            return [f"the re-test record is not {m.RETEST_SCHEMA}"]
        if rec.get("artifact_sha256") != sha or rec.get("finding") != finding.get("id") or rec.get("result") != "pass":
            return [f"the re-test record is not a passed re-test of finding {finding.get('id')!r} on this installer"]
        if not where or rec.get("audit") != where:
            return [f"the re-test record answers the audit {rec.get('audit')!r}, not {where or 'this one'} (a re-test names the audit whose finding it clears)"]
        return []

    def audit_problems(doc, sha, roots, where=""):
        out = []
        if not isinstance(doc, dict) or doc.get("schema") != m.AUDIT_SCHEMA:
            return [f"not a {m.AUDIT_SCHEMA} record"]
        if not (doc.get("real_build") is True and doc.get("real_ui") is True and doc.get("real_credential_store") is True and doc.get("scratch_instance") is False):
            out.append("not an audit of the real installed build through its real UI with the real OS credential store (fakes and scratch instances do not count)")
        for key in ("os_version", "auditor"):
            if not str(doc.get(key) or "").strip():
                out.append(f"no {key}")
        if doc.get("artifact_sha256") != sha:
            out.append(f"an audit of {str(doc.get('artifact_sha256'))[:12]}, not of this installer")
        out += opened_problems("the audit report", doc.get("report_path"), doc.get("report_sha256"), roots)
        findings, counts = doc.get("findings"), doc.get("findings_by_severity")
        if not isinstance(findings, list) or not isinstance(counts, dict) or set(counts) != set(m.SEVERITIES):
            out.append(f"findings and findings_by_severity ({', '.join(m.SEVERITIES)}) are required")
            return out
        if not all(type(counts[s]) is int and counts[s] >= 0 for s in m.SEVERITIES):
            out.append(f"findings_by_severity {counts}: each count is a whole number (not a boolean)")
        ids = [f.get("id") for f in findings if isinstance(f, dict)]
        dup = sorted({str(i) for i in ids if ids.count(i) > 1})
        if dup:
            out.append(f"finding ids {dup} are used twice: each finding is cleared on its own")
        tally = {s: 0 for s in m.SEVERITIES}
        for f in findings:
            if not isinstance(f, dict) or not str(f.get("id") or "").strip():
                out.append(f"a finding {f!r:.60} is not an object with an id")
                continue
            sev = str(f.get("severity", "")).lower()
            if sev not in tally:
                out.append(f"finding {f.get('id')!r}: severity {f.get('severity')!r} is not one of {m.SEVERITIES}")
                continue
            tally[sev] += 1
            if sev in m.BLOCKING_SEVERITIES:
                why = retest_problems(f, sha, roots, where) if f.get("status") in m.CLEARED else [f"status {f.get('status')!r}"]
                if why:
                    out.append(f"open {sev} finding {f.get('id')!r} ({'; '.join(why)}): only {' or '.join(m.CLEARED)} with a passed re-test record of this installer lets it through")
        if any(type(counts[s]) is not int for s in m.SEVERITIES) or tally != {s: counts.get(s) for s in m.SEVERITIES}:
            out.append(f"findings_by_severity {counts} does not count the findings listed {tally}")
        return out

    def harness_of(kind, doc):
        if not isinstance(doc, dict):
            return None, "not a JSON object"
        h = doc.get("harness") if isinstance(doc.get("harness"), dict) else {}
        if "commit" in h or "dirty" in h:
            if m.HEX40.match(str(h.get("commit"))) and h.get("dirty") is False:
                return f"git:{h['commit']}", ""
            return None, "the harness checkout is unknown or dirty"
        if m.HEX64.match(str(h.get("scripts_sha256"))):
            return f"sha256:{h['scripts_sha256']}", ""
        return None, "no harness revision (harness: {commit, dirty: false} or {scripts_sha256, scripts_commit, scripts})"

    def harness_script_allowed(path):
        if ".." in path.split("/") or path.startswith("/"):
            return False
        return path.startswith(m.HARNESS_SCRIPT_DIRS) or bool(m.HARNESS_SCRIPT_FILES.match(path)) or path in m.HARNESS_SCRIPT_HELPERS

    def harness_problems(kind, doc, revision, git, repo):
        if repo is None:
            return ["the harness revision is checked against the repository: give --repo"]
        if revision.startswith("git:"):
            return [] if git.published(revision[4:]) else [f"harness commit {revision[4:16]} is not reachable from {git.names()}: an unpublished harness does not qualify"]
        digest = revision[7:]
        h = doc.get("harness") if isinstance(doc.get("harness"), dict) else {}
        commit, scripts = h.get("scripts_commit"), h.get("scripts")
        if not (isinstance(scripts, list) and scripts and all(isinstance(s, str) and s for s in scripts)):
            return ["a hand-run harness names its scripts (harness.scripts: paths in the repository) and their commit (harness.scripts_commit)"]
        outside = sorted(s for s in scripts if not harness_script_allowed(s))
        if outside:
            return [f"the harness scripts {outside} are not acceptance drivers"]
        if not git.published(str(commit)):
            return [f"the harness scripts' commit {str(commit)[:12]} is not reachable from {git.names()}"]
        blobs = {s: git.blob_sha256(commit, s) for s in scripts}
        missing = sorted(s for s, b in blobs.items() if b is None)
        if missing:
            return [f"the harness scripts {missing} are not regular files in commit {commit[:12]} (a directory or a symbolic link is not a script)"]
        return [] if scripts_digest(blobs) == digest else [f"the harness scripts at {commit[:12]} have the digest {scripts_digest(blobs)[:12]}, not {digest[:12]}"]

    def every_audit_problems(label, sha, roots):
        out = []
        if not m.HEX64.match(sha):
            return out
        for root in roots:
            d = Path(root) / m.AUDITS_DIR / sha
            entries = sorted(d.rglob("*")) if d.is_dir() else []
            for f in entries:
                if f.parent != d or not f.is_file() or f.suffix != ".json":
                    out.append(f"{label}: {m.AUDITS_DIR}/{sha[:12]}.../{f.relative_to(d)}: only audit records (*.json) directly in the directory, which are all read")
            for f in (e for e in entries if e.parent == d and e.is_file() and e.suffix == ".json"):
                try:
                    doc = json.loads(f.read_text(encoding="utf-8"))
                except ValueError:
                    out.append(f"{label}: {m.AUDITS_DIR}/{sha[:12]}.../{f.name} is not JSON")
                    continue
                why = audit_problems(doc, sha, roots, f"{m.AUDITS_DIR}/{sha}/{f.name}")
                if why:
                    out.append(f"{label}: the audit {m.AUDITS_DIR}/{sha[:12]}.../{f.name} refuses this installer: {'; '.join(why)}")
        return out

    for fn in (scripts_digest, sha256_file, open_ref, opened_problems, retest_problems, audit_problems, harness_of, harness_script_allowed,
               harness_problems, every_audit_problems):
        setattr(m, fn.__name__, fn)
    m.__name__ = "mirror"
    return m


def load_gate(path=None):
    """The gate's own module (scripts/release/release_manifest.py of this checkout, or --gate), else the mirror."""
    p = Path(path) if path else GATE_PATH
    if not p.is_file():
        if path:
            raise Refused(f"--gate {path}: no such file")
        return _mirror()
    spec = importlib.util.spec_from_file_location("release_manifest_gate", p)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["release_manifest_gate"] = mod
    spec.loader.exec_module(mod)
    return mod


# ── inputs ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def installer_sha(gate, a) -> tuple:
    """(sha256, file facts) of the installer: hashed from --installer, or as given by --artifact-sha256 (both: they must agree)."""
    facts, sha = {}, None
    if a.installer:
        p = Path(a.installer)
        if not p.is_file():
            raise Refused(f"--installer {a.installer}: no such file")
        sha = gate.sha256_file(p)
        facts = {"file": p.name, "size": p.stat().st_size}
    if a.artifact_sha256:
        given = a.artifact_sha256.lower()
        if not gate.HEX64.match(given):
            raise Refused("--artifact-sha256 must be 64 hex digits")
        if sha and sha != given:
            raise Refused(f"--installer hashes to {sha}, not the --artifact-sha256 {given}")
        sha = given
    if not sha:
        raise Refused("name the installer: --installer FILE or --artifact-sha256 HEX")
    return sha, facts


def harness_block(gate, a, repo: Path):
    """The harness block a record carries: {commit, dirty: false} of a clean checkout, or the hand-run {scripts_sha256, scripts_commit, scripts}
    computed exactly as `release_manifest.py harness-digest` computes it (the same Git and scripts_digest)."""
    git = gate.Git(repo)
    if a.harness_commit:
        if a.harness_scripts_commit or a.harness_script or a.harness_scripts_all:
            raise Refused("name one harness: --harness-commit, or --harness-scripts-commit with its scripts")
        c = a.harness_commit.lower()
        if not gate.HEX40.match(c):
            raise Refused("--harness-commit must be a full 40-hex commit")
        checkout = Path(a.harness_checkout) if a.harness_checkout else repo
        diff = subprocess.run(["git", "-C", str(checkout), "diff", "--quiet", c, "--", HARNESS_DIR], capture_output=True)
        extra = subprocess.run(["git", "-C", str(checkout), "ls-files", "--others", "--exclude-standard", "--", HARNESS_DIR], capture_output=True, text=True)
        if diff.returncode != 0 or extra.returncode != 0 or extra.stdout.strip():
            raise Refused(f"the harness in {checkout} ({HARNESS_DIR}) is not exactly commit {c[:12]}: a dirty harness does not count "
                          "(run the audit from a clean checkout, or name the scripts with --harness-scripts-commit)")
        return {"commit": c, "dirty": False}
    if not a.harness_scripts_commit:
        raise Refused("name the harness: --harness-commit C (a clean checkout) or --harness-scripts-commit C with --harness-script PATH... or --harness-scripts-all")
    c = a.harness_scripts_commit.lower()
    if not gate.HEX40.match(c):
        raise Refused("--harness-scripts-commit must be a full 40-hex commit")
    scripts = list(a.harness_script or [])
    if a.harness_scripts_all:
        r = subprocess.run(["git", "-C", str(repo), "ls-tree", "-r", "--name-only", "--full-tree", c, "--", HARNESS_DIR], capture_output=True, text=True)
        scripts += [s for s in r.stdout.splitlines() if s and gate.Git(repo).blob_sha256(c, s)]
    scripts = sorted(set(scripts))
    if not scripts:
        raise Refused("no harness scripts named")
    blobs = {s: git.blob_sha256(c, s) for s in scripts}
    missing = sorted(s for s, b in blobs.items() if b is None)
    if missing:
        raise Refused(f"the harness scripts {missing} are not regular files in commit {c[:12]}")
    return {"scripts_sha256": gate.scripts_digest(blobs), "scripts_commit": c, "scripts": scripts}


def read_findings(path) -> tuple:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Refused(f"--findings {path}: not readable JSON ({type(e).__name__})")
    defects = []
    if isinstance(data, dict):
        defects = data.get("harness_defects") or []
        data = data.get("findings")
    if not isinstance(data, list) or not isinstance(defects, list):
        raise Refused("--findings: a list of findings, or {\"findings\": [...], \"harness_defects\": [...]}")
    out = []
    for f in data:
        if not isinstance(f, dict):
            raise Refused(f"--findings: {f!r:.60} is not an object")
        f = dict(f)
        f["severity"] = str(f.get("severity", "")).strip().lower()
        f.setdefault("status", "open")
        out.append(f)
    return out, defects


def report_ref(gate, report: str, roots: list) -> tuple:
    p = Path(report)
    if p.is_absolute() or ".." in p.parts:
        raise Refused(f"--report {report}: give the path relative to --root (the gate opens it there; a record names no machine's paths)")
    if p.parts and p.parts[0] == gate.AUDITS_DIR:
        raise Refused(f"--report {report}: never under {gate.AUDITS_DIR}/ (the gate reads every file there as an audit record); use {REPORTS_DIR}/<sha256>/<name>.md")
    found = gate.open_ref(p.as_posix(), roots)
    if found is None:
        raise Refused(f"--report {report}: not found under {', '.join(roots)}")
    return p.as_posix(), gate.sha256_file(found)


def manifest_check(path, sha: str, commit: str) -> str:
    """With --manifest: the installer is one the manifest names, and the commit is its group's."""
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    for name, g in (doc.get("groups") or {}).items():
        for art in g.get("artifacts") or []:
            if art.get("sha256") == sha:
                if art.get("role") != "installer":
                    raise Refused(f"{sha[:12]} is a {art.get('role')} file of {name} in the manifest, not an installer")
                want = (g.get("source") or {}).get("commit")
                if want != commit:
                    raise Refused(f"the manifest builds {sha[:12]} ({name}) from {str(want)[:12]}, not from --source-commit {commit[:12]}")
                return f"{name} / {art.get('variant')}"
    raise Refused(f"the manifest names no file of sha256 {sha[:12]}")


def dump(path: Path, doc: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")


def flag(text: str, name: str) -> bool:
    if text not in BOOL:
        raise Refused(f"{name}: true or false")
    return BOOL[text]


def now_utc() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# ── commands ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def cmd_audit(gate, a) -> int:
    repo = Path(a.repo).resolve()
    root = Path(a.root).resolve() if a.root else repo
    roots = [str(root)] + [str(Path(e).resolve()) for e in a.evidence or []]
    if not NAME.match(a.name or "") or a.name.endswith(".json"):
        raise Refused("--name: letters, digits and ._- (no .json; it is added)")
    sha, facts = installer_sha(gate, a)
    commit = a.source_commit.lower()
    if not gate.HEX40.match(commit):
        raise Refused("--source-commit must be a full 40-hex commit")
    real = {"real_build": flag(a.real_build, "--real-build"), "real_ui": flag(a.real_ui, "--real-ui"),
            "real_credential_store": flag(a.real_credential_store, "--real-credential-store"), "scratch_instance": flag(a.scratch_instance, "--scratch-instance")}
    variant = manifest_check(a.manifest, sha, commit) if a.manifest else None
    findings, defects = read_findings(a.findings)
    report_path, report_sha = report_ref(gate, a.report, roots)
    counts = {s: sum(1 for f in findings if f.get("severity") == s) for s in gate.SEVERITIES}
    doc = {"schema": gate.AUDIT_SCHEMA, "artifact_sha256": sha, "source_commit": commit, "os_version": a.os_version.strip(), "auditor": a.auditor.strip(),
           "audited_at": a.audited_at or now_utc(), **real, "report_path": report_path, "report_sha256": report_sha,
           "findings_by_severity": counts, "findings": findings, "harness": harness_block(gate, a, repo)}
    if facts:
        doc["artifact"] = facts
    if variant:
        doc["variant"] = variant
    if a.environment:
        doc["environment"] = a.environment
    if defects:
        doc["harness_defects"] = defects
    where = f"{gate.AUDITS_DIR}/{sha}/{a.name}.json"
    problems = gate.audit_problems(doc, sha, roots, where)
    revision, why = gate.harness_of("real-build-audit", doc)
    problems += [why] if revision is None else gate.harness_problems("real-build-audit", doc, revision, gate.Git(repo), repo)
    if problems:
        raise Refused("the gate would refuse this audit: " + "; ".join(problems))
    target = root / where
    if target.exists() and not a.replace:
        raise Refused(f"{where} exists (give --replace to write it again)")
    previous = target.read_bytes() if target.exists() else None
    dump(target, doc)
    mine = [p for p in gate.every_audit_problems("installer", sha, roots) if f"/{target.name}" in p]
    if mine:
        target.write_bytes(previous) if previous is not None else target.unlink()
        raise Refused("the gate would refuse the written audit: " + "; ".join(mine))
    for p in gate.every_audit_problems("installer", sha, roots):
        print(f"note: another file under {gate.AUDITS_DIR}/{sha[:12]}... refuses this installer too: {p}", file=sys.stderr)
    print(json.dumps({"kind": "real-build-audit", "path": where, "sha256": gate.sha256_file(target), "harness": revision}))
    return 0


def cmd_retest(gate, a) -> int:
    repo = Path(a.repo).resolve()
    root = Path(a.root).resolve() if a.root else repo
    roots = [str(root)] + [str(Path(e).resolve()) for e in a.evidence or []]
    sha, facts = installer_sha(gate, a)
    if not re.fullmatch(rf"{gate.AUDITS_DIR}/{sha}/[^/]+\.json", a.audit or ""):
        raise Refused(f"--audit must be the audit's path {gate.AUDITS_DIR}/{sha}/<name>.json (a re-test names the audit of this installer it answers)")
    audit_file = root / a.audit
    audit = None
    if audit_file.exists():
        try:
            audit = json.loads(audit_file.read_text(encoding="utf-8"))
        except ValueError:
            raise Refused(f"{a.audit}: not JSON")
        if not any(isinstance(f, dict) and f.get("id") == a.finding for f in audit.get("findings") or []):
            raise Refused(f"{a.audit} has no finding {a.finding!r}")
    elif a.update_audit:
        raise Refused(f"--update-audit: {a.audit} is not written yet (write the re-test first, then the audit with this finding's evidence)")
    if not str(a.finding or "").strip():
        raise Refused("--finding: the id of the finding re-tested")
    if a.result not in ("pass", "fail"):
        raise Refused("--result pass or fail")
    rec = {"schema": gate.RETEST_SCHEMA, "artifact_sha256": sha, "finding": a.finding, "audit": a.audit, "result": a.result,
           "os_version": a.os_version.strip(), "auditor": a.auditor.strip(), "retested_at": a.audited_at or now_utc()}
    if not rec["os_version"] or not rec["auditor"]:
        raise Refused("--os-version and --auditor are required")
    if facts:
        rec["artifact"] = facts
    if a.notes:
        rec["notes"] = a.notes
    if a.report:
        rec["report_path"], rec["report_sha256"] = report_ref(gate, a.report, roots)
    if a.harness_commit or a.harness_scripts_commit:
        rec["harness"] = harness_block(gate, a, repo)
        revision, why = gate.harness_of("real-build-audit", rec)
        problems = [why] if revision is None else gate.harness_problems("real-build-audit", rec, revision, gate.Git(repo), repo)
        if problems:
            raise Refused("the re-test's harness does not count: " + "; ".join(problems))
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{Path(a.audit).stem}.{a.finding}")
    rel = f"{RETESTS_DIR}/{sha}/{stem}.json"
    target = root / rel
    if target.exists() and not a.replace:
        raise Refused(f"{rel} exists (give --replace to write it again)")
    if a.update_audit:
        if a.result != "pass":
            raise Refused("only a passed re-test clears a finding (--update-audit with --result fail)")
        if a.status not in gate.CLEARED:
            raise Refused(f"--status {' or '.join(gate.CLEARED)}")
    dump(target, rec)
    evidence = {"path": rel, "sha256": gate.sha256_file(target)}
    out = {"retest": evidence}
    if audit is None:
        print(f"note: {a.audit} is not written yet: give finding {a.finding!r} the status {' or '.join(gate.CLEARED)} and this evidence "
              f"{json.dumps(evidence)} in the findings file", file=sys.stderr)
    if a.update_audit:
        updated = json.loads(json.dumps(audit))
        for f in updated["findings"]:
            if isinstance(f, dict) and f.get("id") == a.finding:
                f["status"], f["evidence"] = a.status, dict(evidence)
        problems = gate.audit_problems(updated, sha, roots, a.audit)
        if problems:
            target.unlink()
            raise Refused("the gate would still refuse the audit: " + "; ".join(problems))
        dump(audit_file, updated)
        revision, _ = gate.harness_of("real-build-audit", updated)
        out["audit"] = {"kind": "real-build-audit", "path": a.audit, "sha256": gate.sha256_file(audit_file), "harness": revision}
    print(json.dumps(out))
    return 0


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--gate", help="the gate module to check with (default: scripts/release/release_manifest.py of this checkout)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--repo", required=True, help="the repository whose refs/remotes/origin/{main,release/0.6.0} confirm the harness (fetch them first)")
        p.add_argument("--root", help="where audits/, audit-reports/ and audit-retests/ are (default: --repo)")
        p.add_argument("--evidence", action="append", help="another root the gate is given with --evidence (local validation only)")
        p.add_argument("--installer", help="the installer file audited: its sha256 is computed")
        p.add_argument("--artifact-sha256", help="the installer's sha256, when the file is not at hand")
        p.add_argument("--os-version", required=True)
        p.add_argument("--auditor", required=True, help='who drove it, e.g. "independent agent (Claude)"')
        p.add_argument("--audited-at", help="ISO time (default: now, UTC)")
        p.add_argument("--harness-commit", help="the clean commit of the checkout the drivers ran from")
        p.add_argument("--harness-checkout", help="that checkout (default: --repo); its packaging/acceptance/ui_audit/ must equal the commit")
        p.add_argument("--harness-scripts-commit", help="hand-run harness: the reviewed commit that holds the scripts")
        p.add_argument("--harness-script", action="append", help="hand-run harness: a script path in the repository (repeat)")
        p.add_argument("--harness-scripts-all", action="store_true", help=f"hand-run harness: every file under {HARNESS_DIR} at that commit")
        p.add_argument("--replace", action="store_true")

    au = sub.add_parser("audit", help="write audits/<sha256>/<name>.json")
    common(au)
    au.add_argument("--source-commit", required=True, help="the commit the installer was built from (its group's source.commit)")
    for b in ("--real-build", "--real-ui", "--real-credential-store", "--scratch-instance"):
        au.add_argument(b, required=True, choices=("true", "false"))
    au.add_argument("--findings", required=True)
    au.add_argument("--report", required=True, help=f"the report, relative to --root ({REPORTS_DIR}/<sha256>/<name>.md)")
    au.add_argument("--name", required=True, help="the record's file name, without .json")
    au.add_argument("--manifest", help="the release manifest: the installer must be one of its installers, built from --source-commit")
    au.add_argument("--environment", help="a line on the machine: VM or account, desktop session, browser")

    rt = sub.add_parser("retest", help=f"write {RETESTS_DIR}/<sha256>/<audit>.<finding>.json")
    common(rt)
    rt.add_argument("--audit", required=True, help="audits/<sha256>/<name>.json, relative to --root")
    rt.add_argument("--finding", required=True)
    rt.add_argument("--result", required=True, choices=("pass", "fail"))
    rt.add_argument("--report")
    rt.add_argument("--notes")
    rt.add_argument("--update-audit", action="store_true", help="also set the finding's status and evidence in the audit (re-checked by the gate)")
    rt.add_argument("--status", help="with --update-audit: fixed-in-this-artifact or harness-defect")
    return ap


def main(argv=None) -> int:
    a = parser().parse_args(argv)
    try:
        gate = load_gate(a.gate)
        return cmd_audit(gate, a) if a.cmd == "audit" else cmd_retest(gate, a)
    except Refused as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
