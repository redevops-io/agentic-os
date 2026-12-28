#!/usr/bin/env python3
"""Owner-signed acceptance of the findings in one published release asset, for the privacy watch (publish.py watch).

  privacy_acceptance.py propose --report WATCH.json --tag TAG [--release RELEASE.json] --out NEWFILE    an UNSIGNED proposal from a watch report (--json of publish.py watch)
  privacy_acceptance.py verify  --tag TAG                                       the committed record: signature and structure (offline)

WHY. Owner decision 2026-12-26 ("Option A", approved in principle, subject to verification of the private denylist findings before activating
the exceptions): some public release assets are our own files whose findings are reviewed and accepted, not removed: git archives of our
public repositories at recorded commits (test fixtures, documentation placeholders, example addresses, images) and notices tars that carry
upstream authors' copyright texts. The watch keeps failing on them until an acceptance is signed. Nothing here is active until the owner
signs a record: with no record committed, the watch behaves exactly as before.

THE RECORD: packaging/release/privacy-acceptance/<tag>.json, schema redevops.privacy-acceptance/1:

  {"schema": "redevops.privacy-acceptance/1", "tag": TAG, "repository": "OWNER/NAME",
   "assets": [{"name": ASSET, "sha256": GITHUB DIGEST,
               "findings": {RULE: COUNT, ...},                        every rule the watch finds in the asset, with its exact count
               "denylist_locations": [{"location": FP, "count": N}],  every identity.denylist location, by its keyed fingerprint
               "reason": {"category": "public-git-archive", "repository": "OWNER/NAME", "commit": 40 HEX}
                      or {"category": "upstream-copyright-texts", "source_index": INDEX ASSET},
               "denylist_verified_by_owner": true}],
   "note": TEXT, "generated_from": {...}}                             (both optional, informational)

  A denylist location is never written as a member path and line: in a public repository that would point at the term in a public file. It is
  the fingerprint privacy_scan.py prints for it (an HMAC of member path and line under a key derived from the private list), so the watch, which
  holds the list, can compare it exactly, and nobody without the list can tell where it is. The owner sees the paths with `publish.py
  denylist-report`, locally.

THE SIGNATURE: <tag>.json.sig, a detached SSHSIG made with `ssh-keygen -Y sign -n redevops-legal-decision@v1`, by a key of
packaging/legal-allowed-signers whose fingerprint packaging/distribution-gate.json lists (legal_signer_fingerprints): the owner's existing
legal-decision signer, verified by packaging/check-distribution-gate.py's own verify_sshsig_bytes. The release key is refused (the same
separation the legal gate enforces). The record's first field (its schema) and its tag bind the meaning: a legal decision record cannot be read as
an acceptance, and an acceptance cannot be read as a legal decision record (whose first line must be "redevops-legal-decision: N").

WHAT THE WATCH DOES WITH IT. An asset passes only if a VALID signed record for this release names its exact sha256 and the scan of it finds exactly
the recorded counts per rule and exactly the recorded denylist locations. Any extra, changed or missing finding fails as before. A record that is
unsigned, whose signature does not verify, that is for another tag or repository, names an asset the release does not carry with that sha256,
names an installer, a JSON asset (source indexes, inventories, manifests), the notes page or a file a source index lists, names a rule that
can never be accepted (the host-specific identity rules, unscannable files other than unknown binaries), or carries
denylist_verified_by_owner other than true: the watch fails loudly and sets NOTHING aside.

Standard library only.
"""
from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import privacy_scan  # noqa: E402

SCHEMA = "redevops.privacy-acceptance/1"
RECORD_DIR = "packaging/release/privacy-acceptance"
ALLOWED_SIGNERS = "packaging/legal-allowed-signers"
GATE_FILE = "packaging/distribution-gate.json"
NAMESPACE = "redevops-legal-decision@v1"
#: the schemas of the release's source indexes (packaging/sbom/ubuntu_sources.py SCHEMA and APP_SCHEMA; tests check they are the same)
LINUX_INDEX_SCHEMA = "redevops.linux-bundle-sources/1"
APP_INDEX_SCHEMA = "redevops.application-sources/1"
NOTES = "release-notes.md"

TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
HEX40 = re.compile(r"^[0-9a-f]{40}$")
FP_RE = re.compile(r"^[0-9a-f]{32}$")
TOP_KEYS = {"schema", "tag", "repository", "assets"}
OPTIONAL_TOP_KEYS = {"note", "generated_from"}
ASSET_KEYS = {"name", "sha256", "findings", "denylist_locations", "reason", "denylist_verified_by_owner"}
REASON_KEYS = {"public-git-archive": {"category", "repository", "commit"}, "upstream-copyright-texts": {"category", "source_index"}}
#: the rules an acceptance may name: what privacy_scan reports for the bytes of a file. Never the host-specific identity rules (the account and
#: home directory of whoever runs the scan), nor what the watch adds about a release (source.*, acceptance.*, a download that differs), nor a
#: file that could not be read other than an unknown binary (an image in a git archive).
ACCEPTABLE_RULES = frozenset({*privacy_scan.GENERIC_RULES, *privacy_scan.SECRET_RULES, *privacy_scan.EVIDENCE_SECRET_RULES, "secret.private-key",
                              "identity.denylist", "identity.archive-owner", "unscannable.unknown-binary"})
#: what a proposal leaves out with a note: a local run names the account and home directory of its own machine, which CI does not
HOST_RULES = ("identity.running-account", "identity.home-directory")


class Refused(Exception):
    """A reason that may be printed: it names no content."""


def record_paths(tag: str) -> tuple[str, str]:
    if not TAG_RE.match(tag or ""):
        raise Refused("the tag is not a plain release tag")
    rel = f"{RECORD_DIR}/{tag}.json"
    return rel, rel + ".sig"


_GATE_MODULE = "_privacy_acceptance_legal_gate"


def _gate():
    """packaging/check-distribution-gate.py of THIS checkout (the code that runs), whose signature verification the legal gate itself uses."""
    mod = sys.modules.get(_GATE_MODULE)
    if mod is None:
        spec = importlib.util.spec_from_file_location(_GATE_MODULE, HERE.parents[1] / "packaging" / "check-distribution-gate.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sys.modules[_GATE_MODULE] = mod
    return mod


def sshsig_signer(sig: bytes) -> str | None:
    """The SHA256 fingerprint of the public key inside an armored SSHSIG, or None when it cannot be read as one."""
    try:
        lines = sig.decode("ascii").strip().splitlines()
        if not lines or lines[0] != "-----BEGIN SSH SIGNATURE-----" or lines[-1] != "-----END SSH SIGNATURE-----":
            return None
        blob = base64.b64decode("".join(lines[1:-1]), validate=True)
        if blob[:6] != b"SSHSIG":
            return None
        n = int.from_bytes(blob[10:14], "big")
        key = blob[14:14 + n]
        if not n or len(key) != n:
            return None
        return "SHA256:" + base64.b64encode(hashlib.sha256(key).digest()).decode().rstrip("=")
    except (UnicodeDecodeError, ValueError):
        return None


def load(tag: str, root: Path | None = None) -> tuple[dict | None, list[str], bool]:
    """(record, problems, present) for a release tag. present: a record or a signature file exists. A record is returned only when its signature
    verifies and its structure is valid; otherwise problems say why (and never quote its content)."""
    root = Path(root or ROOT)
    if not TAG_RE.match(tag or ""):
        return None, [], False                 # no record can be named for such a tag: the watch is what it was
    rel, sig = record_paths(tag)
    has_doc, has_sig = (root / rel).exists() or (root / rel).is_symlink(), (root / sig).exists() or (root / sig).is_symlink()
    if not has_doc and not has_sig:
        return None, [], False
    if not has_doc:
        return None, [f"{sig} exists without the record it would sign"], True
    if not has_sig:
        return None, [f"{rel} is not signed ({Path(sig).name} is missing): an unsigned record sets nothing aside"], True
    g = _gate()
    allowed = root / ALLOWED_SIGNERS
    try:
        signers = json.loads((root / GATE_FILE).read_text(encoding="utf-8")).get("legal_signer_fingerprints") or []
    except (OSError, ValueError, AttributeError):
        return None, [f"{GATE_FILE} cannot be read, so no signer is known"], True
    problems = list(g.separation_problems(allowed))
    if g.RELEASE_KEY_FPR in signers:
        problems.append(f"{GATE_FILE} lists the release key as a signer: {g.SEPARATION_MSG}")
    try:
        signer = sshsig_signer(g.read_repo_file(root, sig, 1 << 16))
    except OSError:
        signer = None
    if signer == g.RELEASE_KEY_FPR:
        problems.append(f"{sig} is made with the release key, which never signs an acceptance (the legal gate refuses it the same way)")
    if problems:
        return None, problems, True
    data, why = g.verify_sshsig_bytes(root, rel, allowed, signers)
    if why:
        return None, [why], True
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, [f"{rel} is signed but is not JSON"], True
    problems = structure_problems(doc, tag)
    return (None if problems else doc), problems, True


def _count(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def never_accepted(name: str) -> str:
    """Why an asset of this name can never be accepted, or ""."""
    low = name.lower()
    if low.endswith(privacy_scan.INSTALLER_SUFFIXES) or low.endswith(privacy_scan.DESKTOP_INSTALLERS):
        return "an installer"
    if low.endswith(".json"):
        return "a JSON asset (source indexes, inventories and manifests are never accepted)"
    if name == NOTES:
        return "the release notes"
    return ""


def structure_problems(doc, tag: str, *, proposal: bool = False) -> list[str]:
    """Everything that makes a record invalid by itself. proposal=True: the attestation may still be false (an unsigned proposal)."""
    if not isinstance(doc, dict):
        return ["the record is not a JSON object"]
    out = []
    keys = set(doc)
    if not TOP_KEYS <= keys or keys - TOP_KEYS - OPTIONAL_TOP_KEYS:
        out.append(f"the record must have the keys {sorted(TOP_KEYS)} (and optionally {sorted(OPTIONAL_TOP_KEYS)}), and no others")
    if doc.get("schema") != SCHEMA:
        out.append(f"the record's schema is not {SCHEMA}")
    if doc.get("tag") != tag:
        out.append("the record is for another release tag")
    if not isinstance(doc.get("repository"), str) or not REPO_RE.match(doc["repository"]):
        out.append("the record's repository is not OWNER/NAME")
    assets = doc.get("assets")
    if not isinstance(assets, list) or not assets:
        return out + ["the record lists no asset"]
    seen = set()
    for i, e in enumerate(assets):
        where = f"asset {i + 1}"
        if not isinstance(e, dict) or set(e) != ASSET_KEYS:
            out.append(f"{where}: must have exactly the keys {sorted(ASSET_KEYS)}")
            continue
        name = e["name"]
        if not isinstance(name, str) or not name or "/" in name or name in (".", "..") or not name.isprintable():
            out.append(f"{where}: the name is not a file name")
            continue
        where = name
        if name in seen:
            out.append(f"{where}: listed twice")
        seen.add(name)
        why = never_accepted(name)
        if why:
            out.append(f"{where}: {why} can never be accepted")
        if not isinstance(e["sha256"], str) or not HEX64.match(e["sha256"]):
            out.append(f"{where}: sha256 must be 64 lowercase hex characters")
        f = e["findings"]
        if not isinstance(f, dict) or not f:
            out.append(f"{where}: findings must name at least one rule with its count")
            f = {}
        for rule, n in f.items():
            if rule not in ACCEPTABLE_RULES:
                out.append(f"{where}: the rule {str(rule)[:60]} can never be accepted")
            if not _count(n):
                out.append(f"{where}: the count of {str(rule)[:60]} is not a positive integer")
        locs = e["denylist_locations"]
        if not isinstance(locs, list) or any(not isinstance(x, dict) or set(x) != {"location", "count"} or not isinstance(x["location"], str)
                                             or not FP_RE.match(x["location"]) or not _count(x["count"]) for x in locs):
            out.append(f"{where}: denylist_locations must be a list of {{location: 32 hex, count: positive integer}}")
        else:
            if len({x["location"] for x in locs}) != len(locs):
                out.append(f"{where}: a denylist location is listed twice")
            if sum(x["count"] for x in locs) != f.get("identity.denylist", 0):
                out.append(f"{where}: the denylist locations do not add up to the identity.denylist count")
        r = e["reason"]
        cat = r.get("category") if isinstance(r, dict) else None
        if cat not in REASON_KEYS or set(r) != REASON_KEYS[cat]:
            out.append(f"{where}: reason must be one of {sorted(REASON_KEYS)} with exactly its keys")
        elif cat == "public-git-archive":
            if not isinstance(r["repository"], str) or not REPO_RE.match(r["repository"]):
                out.append(f"{where}: reason.repository is not OWNER/NAME")
            if not isinstance(r["commit"], str) or not HEX40.match(r["commit"]):
                out.append(f"{where}: reason.commit must be a full 40-hex commit")
        elif not isinstance(r["source_index"], str) or not r["source_index"].endswith(".json") or "/" in r["source_index"]:
            out.append(f"{where}: reason.source_index must name a source index asset of the release")
        if e["denylist_verified_by_owner"] is not True and not (proposal and e["denylist_verified_by_owner"] is False):
            out.append(f"{where}: denylist_verified_by_owner is not true: the owner has not attested that every denylist finding was verified")
    return out


def release_problems(doc: dict, repo: str, rel: dict, index_docs: dict, listed) -> list[str]:
    """What makes a valid record wrong for this release: its repository, assets it names that the release does not carry with that GitHub digest,
    files a source index lists, and reasons the release's own source indexes do not back."""
    out = []
    if doc["repository"] != repo:
        out.append("the record is for another repository")
    assets = {str(a.get("name")): a for a in rel.get("assets") or []}
    apps = [f for d in index_docs.values() if isinstance(d, dict) and d.get("schema") == APP_INDEX_SCHEMA
            for f in d.get("files") or [] if isinstance(f, dict)]
    for e in doc["assets"]:
        name = e["name"]
        a = assets.get(name)
        if a is None:
            out.append(f"{name}: the release has no such asset")
        elif a.get("digest") != "sha256:" + e["sha256"]:
            out.append(f"{name}: GitHub's digest of the asset is not the recorded sha256")
        if name in index_docs:
            out.append(f"{name}: a source index can never be accepted")
        if name in listed:
            out.append(f"{name}: a source index lists it as upstream source: it is set aside only as verified upstream bytes, never accepted")
        r = e["reason"]
        if r["category"] == "public-git-archive":
            if not any(f.get("asset") == name and f.get("kind") == "git-archive" and f.get("commit") == r["commit"]
                       and f.get("sha256") == e["sha256"] and f.get("url") == f"https://github.com/{r['repository']}" for f in apps):
                out.append(f"{name}: no application-sources index of the release lists it as the git archive of {r['repository']} at that commit "
                           "with this sha256")
        elif (index_docs.get(r["source_index"]) or {}).get("schema") != LINUX_INDEX_SCHEMA:
            out.append(f"{name}: reason.source_index is not a linux-bundle-sources index of the release")
    return out


def compare(entry: dict, counts: dict, locations: dict) -> list[str]:
    """The differences between what the record accepts for an asset and what the scan found, as counts only (never a location)."""
    want = entry["findings"]
    out = [f"{rule}: recorded {want.get(rule, 0)}, found {counts.get(rule, 0)}"
           for rule in sorted(set(want) | set(counts)) if want.get(rule, 0) != counts.get(rule, 0)]
    recorded = {x["location"]: x["count"] for x in entry["denylist_locations"]}
    if recorded != locations:
        new = sorted(set(locations) - set(recorded))
        gone = sorted(set(recorded) - set(locations))
        other = sorted(k for k in set(recorded) & set(locations) if recorded[k] != locations[k])
        out.append(f"identity.denylist locations: {len(new)} new, {len(gone)} no longer found, {len(other)} with another count"
                   + (f" (new: {', '.join(new[:8])}{' ...' if len(new) > 8 else ''})" if new else ""))
    return out


# ------------------------------------------------------------------------------------------------------------------ the proposal
def names_for_labels(release: dict | None, tag: str) -> dict[str, tuple[str, str]]:
    """{label: (asset name, sha256)} from the release as the GitHub API gives it (gh api repos/<repo>/releases/tags/<tag>). A watch run with the
    denylist prints each file by a label of its bytes or id, never its name (privacy_scan.asset_labels); the proposal needs the names back."""
    if release is None:
        return {}
    if release.get("tag_name") != tag:
        raise Refused("the --release file is another release than --tag")
    by_name = {str(a.get("name")): a for a in release.get("assets") or []}
    return {label: (name, str(by_name[name].get("digest") or "").removeprefix("sha256:"))
            for name, label in privacy_scan.asset_labels(release.get("assets") or []).items()}


def _is_label(text: str) -> bool:
    return bool(re.fullmatch(r"(sha256:[0-9a-f]{16}|asset-id:\d+)(#\d+)?", text))


def propose(report: dict, tag: str, report_sha256: str, release: dict | None = None) -> tuple[dict, list[str]]:
    """An UNSIGNED proposal for one release of a watch report: every asset with findings that may be accepted, its exact counts and denylist
    locations, a reason inferred from the release's source indexes, and denylist_verified_by_owner false. Returns (proposal, notes).
    A report made with the denylist names files by label: `release` (the GitHub API's release) gives their names back."""
    rels = [r for r in report.get("releases") or [] if r.get("tag") == tag]
    if len(rels) != 1:
        raise Refused("the report does not hold exactly one scan of that release")
    r = rels[0]
    if not r.get("repository") or "assets" not in r:
        raise Refused("the report is from a watch without per-asset results (an older scanner): run the watch again")
    names = names_for_labels(release, tag)

    def real(label: str, digest: str | None = None) -> str:
        if not _is_label(label):
            return label
        if label not in names:
            raise Refused(f"{label}: no asset of the release has that label; pass --release with the output of "
                          f"gh api repos/{r['repository']}/releases/tags/{tag}")
        name, sha = names[label]
        if digest is not None and digest != sha:
            raise Refused(f"{label}: the release's digest of {name} is not the one the report gives")
        return name

    notes, entries = [], []
    linux = [real(n) for n in r.get("linux_source_indexes") or []]
    for a in r["assets"]:
        name, counts = real(a["name"], a.get("sha256")), dict(a["findings"])
        if not counts:
            continue
        why = never_accepted(name)
        host = [k for k in counts if k in HOST_RULES]
        if why or not a.get("sha256"):
            notes.append(f"{name}: left out: {why or 'no GitHub digest'}; its findings stay findings")
            continue
        if host:
            notes.append(f"{name}: left out the host-specific rule(s) {', '.join(host)}: this run's own account or home directory, which CI does not see. "
                         "If they are real, the asset cannot be accepted")
            for k in host:
                counts.pop(k)
        bad = sorted(k for k in counts if k not in ACCEPTABLE_RULES)
        if bad:
            notes.append(f"{name}: left out: the rule(s) {', '.join(bad)} can never be accepted")
            continue
        git = a.get("git_archive")
        if git:
            reason = {"category": "public-git-archive", "repository": git["repository"], "commit": git["commit"]}
        else:
            reason = {"category": "upstream-copyright-texts", "source_index": linux[0] if len(linux) == 1 else "CHOOSE: " + " | ".join(linux)}
            if len(linux) != 1:
                notes.append(f"{name}: choose the source index whose packages' copyright texts this file carries ({', '.join(linux) or 'none found'})")
        entries.append({"name": name, "sha256": a["sha256"], "findings": dict(sorted(counts.items())),
                        "denylist_locations": [{"location": k, "count": v} for k, v in sorted(a.get("denylist_locations", {}).items())],
                        "reason": reason, "denylist_verified_by_owner": False})
    if not entries:
        raise Refused("no asset of that release has findings that could be accepted")
    if not r.get("denylist_terms"):
        notes.append("the report was made WITHOUT the private denylist: it has no identity.denylist counts, so the watch (which has the list) "
                     "would not match it. Use a report of the CI watch or a local run with the list")
    doc = {"schema": SCHEMA, "tag": tag, "repository": r["repository"], "assets": entries,
           "note": "UNSIGNED PROPOSAL. Review every entry, verify every denylist location (publish.py denylist-report), set denylist_verified_by_owner "
                   "to true only for what was verified, then sign (docs/release/PRIVACY_ACCEPTANCE.md).",
           "generated_from": {"report_sha256": report_sha256, "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}}
    return doc, notes


def _command(argv) -> int:
    ap = privacy_scan._QuietParser(prog="privacy_acceptance.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True, parser_class=privacy_scan._QuietParser)
    p = sub.add_parser("propose")
    p.add_argument("--report", type=Path, required=True)
    p.add_argument("--tag", required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--release", type=Path, help="gh api repos/<repo>/releases/tags/<tag> > FILE: gives back the names of files the report labels")
    v = sub.add_parser("verify")
    v.add_argument("--tag", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "propose":
        if a.out.exists():
            raise Refused("the output file exists; a proposal is always a new file")
        raw = a.report.read_bytes()
        release = json.loads(a.release.read_text(encoding="utf-8")) if a.release else None
        doc, notes = propose(json.loads(raw), a.tag, hashlib.sha256(raw).hexdigest(), release)
        a.out.write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")
        for n in notes:
            print(f"NOTE {n}")
        total = {}
        for e in doc["assets"]:
            for k, c in e["findings"].items():
                total[k] = total.get(k, 0) + c
        print(f"UNSIGNED proposal for {a.tag}: {len(doc['assets'])} asset(s), {sum(total.values())} finding(s): "
              + ", ".join(f"{k} {c}" for k, c in sorted(total.items())))
        print(f"written to {a.out.name}; it is inactive until it is reviewed, attested, signed and committed")
        return 0
    doc, problems, present = load(a.tag)
    if not present:
        print(f"no acceptance record for {a.tag}: the watch scans every asset as before")
        return 0
    for p_ in problems:
        print(f"REFUSED: {p_}")
    if problems:
        return 1
    print(f"{a.tag}: signature and structure verify: {len(doc['assets'])} asset(s). The watch still compares every count, location and digest.")
    return 0


def main(argv=None) -> int:
    try:
        return _command(argv)
    except Refused as e:
        print(f"privacy acceptance: REFUSED: {e}", file=sys.stderr)
        return 1
    except (SystemExit, KeyboardInterrupt):
        raise
    except BaseException as e:  # noqa: BLE001 - an error text can quote a path or a name
        print(f"privacy acceptance: internal error ({type(e).__name__})", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
