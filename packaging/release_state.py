#!/usr/bin/env python3
"""The release state of a desktop build: one build input, and the publication check that pairs it with a channel.

A build says what it is on the launcher's first screen ("Private candidate, release line r0-prime.") and in About. That label is
fixed when the build is made, but whether the build qualifies is only known afterwards. So the label is set by ONE explicit build
input, and the tools that publish refuse every build whose label does not match where it is going:

  REDEVOPS_RELEASE_STATE   private-candidate (the default: unset or empty)   internal testing
                           release-candidate                                 public pre-release testing
                           release                                           qualified production distribution

Any other value is refused (exit 2); nothing is trimmed or guessed. The state is written into the About record
(about.json, build.release_state) by packaging/notices/generate_about.py, and the launcher and the web About page show what the
record says. Rules at build time (generate_about.py refuses the record, exit 3):
  * a release candidate or a release is a DISTRIBUTION build: the distribution gate is enforced exactly as with
    REDEVOPS_DISTRIBUTION_BUILD=1 (check-distribution-gate.py treats the state as that switch), so every legal decision is DECIDED and
    signed and every About slot is filled;
  * it is built from a clean checkout (no changed file);
  * it is built by a GitHub Actions run of this repository, started by a push or a manual dispatch, on main or a release/* branch
    (a release only on a release/* branch).
    A local build, a pull-request build or a build on any other branch can only be a private candidate. (The context is read from the
    runner's environment variables: a tripwire against mistakes, not an authentication. What a person cannot fake is the
    publication check below: the publishing workflows take their files only from runs they verify themselves.)

Rules at publication (`check`): every installer about to go to a public channel carries an About record whose state is the one that
channel takes. A private candidate goes to no public channel, and a release candidate or a release goes to no channel but its own:

  github-prerelease, snap-edge, snap-beta, snap-candidate   release-candidate
  github-release, snap-stable, microsoft-store              release

So a GitHub prerelease pairs with a release candidate and a release that is not a prerelease pairs with a release. Promoting a
prerelease to a release does not change its files: a release-candidate build is refused there and the release is built again as
`release`, from the same commit, and qualified as that build. A build made as a release that then fails qualification is simply
never published.

  release_state.py get                                print the state of this environment (exit 2 if the value is not allowed)
  release_state.py check-build                        the state of this environment may be built here (CI context; exit 3 if not)
  release_state.py check --channel CH FILE|DIR...     every installer (dmg, pkg, msi, msix, exe, deb, rpm, AppImage, snap) or about.json
                                                      given has the state CH takes (exit 3 if not, 2 if a file cannot be read or opened)
  release_state.py installers --release-json J        the installer and signing-evidence assets of that page that check-release reads
  release_state.py check-release --release-json J DIR...   the same for a published GitHub release, the channel taken from its page
                                                      (prerelease or not): run after publication and after every promotion

Standard library only; the installers are opened with the same code and tools as scripts/release/privacy_scan.py (7-Zip, msiextract,
unsquashfs, hdiutil). The Mac App Store build is not checked here: it has its own identity and goes only through App Store Connect.
"""
from __future__ import annotations

import argparse
import importlib.util
import io
import json
import os
import re
import sys
import tarfile
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
ENV = "REDEVOPS_RELEASE_STATE"
REPOSITORY = "redevops-io/agentic-os"
BUILD_EVENTS = ("push", "workflow_dispatch")
_BUILD_REF = re.compile(r"^refs/heads/(main|release/[A-Za-z0-9._-]+)$")
_RELEASE_REF = re.compile(r"^refs/heads/release/[A-Za-z0-9._-]+$")     # a release (production) is built only on a release branch


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# The three states, their labels and the default are the About record's (agentic_os/about_record.py, the one definition).
_REC = _load(ROOT / "agentic_os" / "about_record.py", "_release_state_record")
STATES = _REC.RELEASE_STATES
DEFAULT = _REC.DEFAULT_RELEASE_STATE
LABELS = _REC.RELEASE_STATE_LABELS

#: public channel -> the one state it takes
CHANNELS = {
    "github-prerelease": "release-candidate",
    "snap-edge": "release-candidate",
    "snap-beta": "release-candidate",
    "snap-candidate": "release-candidate",
    "github-release": "release",
    "snap-stable": "release",
    "microsoft-store": "release",
}
# every installer format this project publishes or might: one this tool cannot open is refused (exit 2), never passed over
#: The releases of this repository that carry desktop installers and were published before the release state existed (listed from the
#: releases page on 2026-12-23): their installers say "private candidate" whatever the page says (r0prime-v0.1.12 was promoted from
#: prerelease to release without a rebuild). `check-release` names them and does not refuse them. Closed: no tag is added to it.
PRE_STATE_TAGS = frozenset({"v0.3.2", "v0.6.1", *(f"r0prime-v0.1.{n}" for n in range(2, 13))})
INSTALLERS = (".dmg", ".pkg", ".msi", ".msix", ".appx", ".exe", ".deb", ".rpm", ".appimage", ".snap")


#: archives that can carry an installer or an app (Tauri updater archives such as .app.tar.gz, .AppImage.tar.gz, .nsis.zip, .msi.zip; a
#: zipped .app): staged for publication only through the same check, which refuses what it cannot open (exit 2)
_WRAPPED = re.compile(r"\.(dmg|pkg|msi|msix|appx|exe|deb|rpm|appimage|snap|app|nsis)\.(zip|tar|tar\.gz|tgz|tar\.xz|tar\.zst|7z)$")


def is_installer_name(name: str) -> bool:
    """Whether a file of this name is an installer, or an archive that wraps one, for the publication checks."""
    leaf = name.lower()
    return leaf.endswith(INSTALLERS) or bool(_WRAPPED.search(leaf))


class Refused(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code = code


def state_from_env(env=None) -> str:
    """The state this build input names. Unset or empty: the default. Anything but the three exact values raises Refused(2)."""
    env = os.environ if env is None else env
    raw = env.get(ENV, "")
    if raw == "":
        return DEFAULT
    if raw not in STATES:
        raise Refused(2, f"{ENV} must be exactly one of {', '.join(STATES)} (or unset for {DEFAULT}); the value given is not one of them")
    return raw


def build_context_problems(state: str, env=None) -> list[str]:
    """Why `state` may not be built in this environment ([] = it may). A private candidate may be built anywhere."""
    if state == DEFAULT:
        return []
    env = os.environ if env is None else env
    out = []
    if env.get("GITHUB_ACTIONS") != "true":
        out.append("it is not a GitHub Actions build: a local build is a private candidate")
    if env.get("GITHUB_REPOSITORY") != REPOSITORY:
        out.append(f"it is not a build of {REPOSITORY}")
    if env.get("GITHUB_EVENT_NAME") not in BUILD_EVENTS:
        out.append("it was not started by a push or a manual dispatch (a pull-request build is a private candidate)")
    if not _BUILD_REF.match(env.get("GITHUB_REF", "")):
        out.append("it is not a build of main or a release/* branch")
    elif state == "release" and not _RELEASE_REF.match(env.get("GITHUB_REF", "")):
        out.append("a release is built only on a release/* branch (main builds release candidates)")
    return [f"a {LABELS[state].lower()} build is refused here: {p}" for p in out]


def channel_problem(state: str, channel: str) -> str | None:
    """Why a build of `state` must not go to `channel` (None: it may)."""
    want = CHANNELS.get(channel)
    if want is None:
        return f"unknown channel {channel!r} (known: {', '.join(sorted(CHANNELS))})"
    if state == want:
        return None
    return f"the build is a {LABELS[state].lower()} and channel {channel} takes only a {LABELS[want].lower()}"


# ------------------------------------------------------------------------------------------------------------------- reading
def _deb_records(data: bytes) -> list[bytes]:
    """about.json files under a Licenses folder of a .deb (an ar archive whose data.tar.* holds the files)."""
    if data[:8] != b"!<arch>\n":
        raise Refused(2, "not a deb (no ar header)")
    out, at = [], 8
    while at + 60 <= len(data):
        head = data[at:at + 60]
        field = head[48:58].strip()
        if head[58:60] != b"`\n" or not field.isdigit():                      # a malformed member header: no guessing past it
            raise Refused(2, "the deb is not a well-formed ar archive")
        name, size = head[:16].decode("ascii", "replace").strip().rstrip("/"), int(field)
        if at + 60 + size > len(data):
            raise Refused(2, "the deb is truncated")
        body = data[at + 60:at + 60 + size]
        at += 60 + size + (size & 1)
        if name.startswith("data.tar"):
            try:
                with tarfile.open(fileobj=io.BytesIO(body), mode="r:*") as t:
                    for m in t:
                        if m.isfile() and _is_record_path(m.name):
                            out.append(t.extractfile(m).read())
            except (tarfile.TarError, EOFError, OSError) as e:
                raise Refused(2, f"the deb's {name} cannot be read: {e.__class__.__name__}")
    return out


def _is_record_path(path: str) -> bool:
    parts = [p for p in re.split(r"[\\/]", path) if p not in ("", ".")]
    return len(parts) >= 2 and parts[-1] == "about.json" and parts[-2] == "Licenses"


def records_in(path: Path) -> list[bytes]:
    """The bytes of every About record in an installer (or of the about.json given). Refused(2) when it cannot be opened."""
    leaf = path.name.lower()
    try:
        data = path.read_bytes()
    except OSError as e:
        raise Refused(2, f"{path.name}: cannot be read ({e.__class__.__name__})")
    if leaf == "about.json":
        return [data]
    if leaf.endswith(".deb"):
        return _deb_records(data)
    scan = _load(ROOT / "scripts" / "release" / "privacy_scan.py", "_release_state_open")
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "w"
        work.mkdir()
        src = work / "input"
        src.symlink_to(path.resolve())
        out = work / "out"
        out.mkdir()
        if scan.extract_installer(src, out, leaf, data, []) is None:
            raise Refused(2, f"{path.name}: the installer could not be opened (7-Zip, msiextract, unsquashfs or hdiutil is needed)")
        found = []
        for d, _, files in os.walk(out):
            for f in files:
                p = Path(d) / f
                if _is_record_path(str(p.relative_to(out))) and p.is_file() and not p.is_symlink():
                    found.append(p.read_bytes())
        return found


def state_of(path: Path) -> str:
    """The release state the installer (or about.json) states. Refused(2) when no valid About record is found, or when two disagree."""
    raws = records_in(path)
    if not raws:
        raise Refused(2, f"{path.name}: no About record (Licenses/about.json) was found in it")
    states = set()
    for raw in raws:
        doc, errs = _REC.parse_record(raw)
        if doc is None or errs:
            raise Refused(2, f"{path.name}: its About record is not valid ({(errs or ['unreadable'])[0]})")
        states.add(_REC.release_state(doc))
    if len(states) != 1:
        raise Refused(2, f"{path.name}: its About records state different release states {sorted(states)}")
    return states.pop()


def _targets(items: list[str]) -> list[Path]:
    out = []
    for it in items:
        p = Path(it)
        if not p.exists():
            raise Refused(2, f"{p.name}: no such file or directory (an unmatched pattern?)")
        if p.is_dir():
            out += sorted(q for q in p.rglob("*") if q.is_file() and (is_installer_name(q.name) or q.name == "about.json"))
        elif is_installer_name(p.name) or p.name == "about.json":
            out.append(p)
    return out


#: what a signing run writes into its EVIDENCE.txt when it ran without --distribution (signing-common.sh, sign_windows_r0prime_v3.sh,
#: sign_and_notarize_r0prime_macos_v3.sh): the distribution gate and the distribution About check did not run at signing
PRIVATE_SIGNING = re.compile(rb"PRIVATE-CANDIDATE signing", re.I)
#: what the same scripts write when they ran with --distribution (the gate and the distribution About check passed at signing)
DISTRIBUTION_SIGNING = re.compile(rb"gate:? enforced \(--distribution\) and passed")
#: installers that are signed (Authenticode, Developer ID): published only with the evidence of a distribution-mode signing run
SIGNED_INSTALLERS = (".dmg", ".pkg", ".msi", ".msix", ".appx", ".exe")


def is_evidence_name(name: str) -> bool:
    leaf = name.lower()
    return "evidence" in leaf and leaf.endswith(".txt")


def signing_evidence_problem(data: bytes) -> str | None:
    """Why this signing evidence may not go to a public channel (None: it may): it must record distribution-mode signing and nothing else."""
    if PRIVATE_SIGNING.search(data):
        return "records private-candidate signing (signed without --distribution)"
    if not DISTRIBUTION_SIGNING.search(data):
        return "does not record distribution-mode signing (no 'gate enforced (--distribution) and passed' line)"
    return None


def _evidence(items: list[str]) -> list[Path]:
    out = []
    for it in items:
        p = Path(it)
        cands = sorted(q for q in p.rglob("*") if q.is_file()) if p.is_dir() else [p] if p.is_file() else []
        out += [q for q in cands if is_evidence_name(q.name)]
    return out


def evidence_problems(items: list[str]) -> list[tuple[int, str]]:
    """A release candidate or a release is signed in distribution mode (--distribution): an evidence file that records private-candidate
    signing goes to no public channel, so a label is never published with the evidence of a less-gated signing run (exit 3)."""
    out = []
    for f in _evidence(items):
        try:
            problem = signing_evidence_problem(f.read_bytes())
        except OSError as e:
            out.append((2, f"{f.name}: cannot be read ({e.__class__.__name__})"))
            continue
        if problem:
            out.append((3, f"{f.name}: {problem}; a public channel takes only the evidence of distribution-mode signing"))
    return out


def signed_without_evidence(files: list[Path], items: list[str]) -> list[tuple[int, str]]:
    """A signed installer (dmg, pkg, msi, msix, appx, exe) goes to a public channel only next to the evidence of its signing run."""
    signed = [f.name for f in files if f.name.lower().endswith(SIGNED_INSTALLERS)]
    if signed and not _evidence(items):
        return [(3, f"{', '.join(signed)}: signed installer(s) without signing evidence (EVIDENCE*.txt) among the files: nothing shows "
                    "that the signing run enforced the distribution gate")]
    return []


def check(channel: str, items: list[str]) -> list[tuple[int, str]]:
    """Problems for publishing these files to `channel`, as (exit code, message): 3 for a state the channel does not take, 2 for a file
    whose state cannot be read. [] = every installer may go there. Files that are not installers (evidence, checksum lists, manifests,
    SBOMs) carry no label and are passed over, except that an EVIDENCE*.txt recording private-candidate signing is refused; at least one
    installer must be named."""
    if channel not in CHANNELS:
        return [(2, channel_problem(DEFAULT, channel))]
    try:
        files = _targets(items)
    except Refused as r:
        return [(r.code, str(r))]
    if not files:
        return [(2, "no installer or about.json was given: nothing says what these files are")]
    out = evidence_problems(items) + signed_without_evidence(files, items)
    for f in files:
        try:
            st = state_of(f)
        except Refused as r:
            out.append((r.code, str(r)))
            continue
        p = channel_problem(st, channel)
        print(f"{f.name}: {LABELS[st].lower()}{'' if p is None else ' - REFUSED'}")
        if p:
            out.append((3, f"{f.name}: {p}"))
    return out


def release_channel(release: dict) -> str:
    """The channel a GitHub release is: a prerelease takes a release candidate, any other release (draft or published) a release."""
    return "github-prerelease" if release.get("prerelease") is True else "github-release"


def installer_assets(release: dict) -> list[str]:
    """The names of the release's assets that are installers (the release API's own list, not what was downloaded)."""
    return sorted(a["name"] for a in release.get("assets") or [] if isinstance(a, dict) and isinstance(a.get("name"), str)
                  and is_installer_name(a["name"]))


def evidence_assets(release: dict) -> list[str]:
    """The names of the release's signing evidence assets (EVIDENCE*.txt)."""
    return sorted(a["name"] for a in release.get("assets") or [] if isinstance(a, dict) and isinstance(a.get("name"), str)
                  and is_evidence_name(a["name"]))


def check_release(release: dict, items: list[str]) -> list[tuple[int, str]]:
    """`check` for the assets of a published GitHub release (`gh api repos/O/R/releases/tags/TAG`), with the channel the release page
    itself states. Finds a promotion (prerelease -> release) of files built as release candidates, and a hand upload of a private
    candidate. A release with no installer (a kernel release) has nothing to check. Every installer the release lists must be among the
    files given. Releases in PRE_STATE_TAGS are reported and passed."""
    tag = release.get("tag_name")
    if not isinstance(tag, str) or not tag or not isinstance(release.get("assets", []), list):
        return [(2, "the release JSON has no tag_name or no asset list")]
    channel = release_channel(release)
    if tag in PRE_STATE_TAGS:
        print(f"{tag}: published before the release state existed; its installers are not checked against channel {channel}")
        return []
    listed = installer_assets(release)
    if not listed:
        print(f"{tag}: no installer among the release's assets; nothing carries a release state")
        return []
    print(f"{tag}: channel {channel}; {len(listed)} installer(s) listed")
    try:
        given = {f.name for f in _targets(items)}
    except Refused as r:
        return [(r.code, str(r))]
    given |= {f.name for f in _evidence(items)}
    missing = [n for n in listed + evidence_assets(release) if n not in given]
    if missing:
        return [(2, f"{len(missing)} installer(s) or evidence file(s) on the release were not given to the check: {', '.join(missing)}")]
    return check(channel, items)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("get", help="print the state this environment's REDEVOPS_RELEASE_STATE names")
    sub.add_parser("check-build", help="refuse a release candidate or a release outside a CI build of main or release/*")
    c = sub.add_parser("check", help="refuse installers whose release state does not match the channel")
    c.add_argument("--channel", required=True, choices=sorted(CHANNELS))
    c.add_argument("files", nargs="+")
    i = sub.add_parser("installers", help="the installer assets of a release page that check-release reads (none for a release before the state)")
    i.add_argument("--release-json", required=True, type=Path)
    r = sub.add_parser("check-release", help="check a published GitHub release's assets against the channel its page states")
    r.add_argument("--release-json", required=True, type=Path, help="gh api repos/OWNER/REPO/releases/tags/TAG")
    r.add_argument("files", nargs="+")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "get":
            print(state_from_env())
            return 0
        if a.cmd == "check-build":
            st = state_from_env()
            probs = build_context_problems(st)
            for p in probs:
                print("RELEASE STATE:", p, file=sys.stderr)
            if probs:
                return 3
            print(f"release state: {st} ({LABELS[st]})")
            return 0
        if a.cmd == "installers":
            try:
                release = json.loads(a.release_json.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                raise Refused(2, f"the release JSON cannot be read ({e.__class__.__name__})")
            if not isinstance(release, dict):
                raise Refused(2, "the release JSON is not an object")
            if release.get("tag_name") not in PRE_STATE_TAGS:
                if installer_assets(release):
                    for name in installer_assets(release) + evidence_assets(release):
                        print(name)
            return 0
        if a.cmd == "check-release":
            try:
                release = json.loads(a.release_json.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                raise Refused(2, f"the release JSON cannot be read ({e.__class__.__name__})")
            if not isinstance(release, dict):
                raise Refused(2, "the release JSON is not an object")
            probs = check_release(release, a.files)
            channel = release_channel(release)
        else:
            probs = check(a.channel, a.files)
            channel = a.channel
    except Refused as r:
        print("RELEASE STATE:", r, file=sys.stderr)
        return r.code
    for _, p in probs:
        print("RELEASE STATE: REFUSED:", p, file=sys.stderr)
    if probs:
        return max(code for code, _ in probs)
    if a.cmd == "check-release" and (release.get("tag_name") in PRE_STATE_TAGS or not installer_assets(release)):
        return 0
    print(f"every installer given is a {LABELS[CHANNELS[channel]].lower()}, as channel {channel} requires")
    return 0


if __name__ == "__main__":
    sys.exit(main())
