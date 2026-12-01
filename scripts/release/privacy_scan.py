#!/usr/bin/env python3
"""Refuse to publish personal or secret data.

  privacy_scan.py scan PATH... [--require-open] [--denylist FILE]... [--license-file FILE] [--json OUT]
  privacy_scan.py stage --into NEWDIR [PUBLISHED_NAME=]FILE...   scan first, then copy under the published names; any finding: nothing is copied
  privacy_scan.py encode-denylist FILE | gh secret set PRIVACY_DENYLIST   the one-line form a CI secret must have; never to a terminal

Why: signing evidence is written on a person's machine and published as a release asset. Tool output in it can name that person's account and
home directory, and credentials or private network details can end up in any record. This check runs at every step that leads to publication.

Output never contains a matched value. A finding is reported as RULE, LOCATION (file, archive member, line) and count; locations are themselves
redacted, because an archive member can be called after a person. Exit status: 0 clean, 1 findings or something could not be scanned,
2 the check itself is misconfigured. Scanning nothing is not a pass.

TWO PROFILES, chosen by the published file's name
  evidence   every file that is not an installer (signing evidence, checksum lists, manifests, signatures, SBOMs, notes, zip/tar archives).
             EVERY rule applies, at every depth of every archive. It fails closed: a file or member that cannot be read, decompressed or
             understood (unknown binary, corrupt or encrypted archive, symlink, too deep or too large) is itself a finding.
  installer  .dmg .msi .exe .deb .AppImage .rpm .snap .msix .pkg. Containers are opened where a tool exists (zip, tar, gzip, xz, bzip2, ar/deb and
             PyInstaller natively; dmg, msi, NSIS, AppImage, rpm and snap with 7zz/7z/msiextract/unsquashfs/hdiutil). A container that cannot
             be opened is reported as NOT OPENED, and with --require-open it is a failure. Installers carry thousands of third-party files, whose
             build paths, maintainer addresses and example network addresses are not ours, so ONLY these rules apply inside them:
               identity.*  the running account name, its home directory and the private denylist
               secret.*    tokens and credentials (not the documentation-prone shapes: JWT, bearer, basic auth, password in URL).
                           secret.private-key applies only to TEXT members that carry a key body: libraries such as libgnutls embed self-test
                           private keys inside the binary. A stray key FILE in an installer is text and is found.

IDENTITIES ARE NEVER WRITTEN IN THIS REPOSITORY. Account names are detected by shape (a home directory path, the owner column of `ls -l`, the
owner field of a tar header). In addition the running account name is taken at run time, and a private denylist may be supplied from outside the
repository: --denylist FILE, PRIVACY_DENYLIST_FILE=<path> (one term per line, # comments) or PRIVACY_DENYLIST (newline separated, or the
single line "b64:<base64 of that text>", which is the only form accepted under GitHub Actions). A term of several words also matches them
joined or separated by . _ + - or spaces. --require-denylist refuses to run without one.

NOTHING PRIVATE REACHES A LOG, AND THIS DOES NOT RELY ON SECRET MASKING (which misses lines of a multi-line value and substrings)
  * No matched value and no term is ever printed or written to the report.
  * With a private denylist loaded, no archive member name is printed at all: members are numbered (member-3.txt). Without one, a part of a
    location that contains any fragment of an identity, however it is spelled or separated, is replaced.
  * Errors never repeat content, paths or arguments: an unexpected exception prints its type only, usage errors do not echo the command line,
    warnings and unraisable-exception output are suppressed.
  * The denylist variables are removed from this process's environment once read, so no tool started to open an installer inherits them.
  The one thing a workflow shows is the single opaque line of the secret in a step's own environment header, which GitHub masks as one exact
  string. Workflows must not print their environment or reference the variable in a command (tests/test_privacy_scan.py checks them).

ALLOWANCES (all narrow, all here; evidence gets only the first three)
  * CI runner and operating system home directories (ALLOWED_HOME_NAMES) and placeholders such as <user>, <home>, $USER, %USERNAME%.
  * Automated no-reply addresses (AUTOMATED_EMAILS), GitHub's no-reply domain and the reserved example domains (RFC 2606). Public contact
    addresses of the project are NOT written here: whoever runs the check names them in PRIVACY_PUBLIC_EMAILS (whitespace or comma
    separated, whole addresses only). Without it they are reported like any other address.
  * host.docker.internal, gateway.docker.internal and metadata.google.internal, which name no particular machine.
  * LICENSE PASSAGE, installers and licence/notices files only, identity rules only: LICENSE.md deliberately names its author. The allowance is
    the exact paragraph of LICENSE.md whose sha256 is in LICENSE_PASSAGE_SHA256 (the two wordings the two lines carry, whichever line the
    scanner is checked out from; none at all if its own LICENSE.md carries neither): those bytes, and nothing else, are ignored. The same name
    anywhere else is still a finding. If the paragraph changes, the allowance stops applying until the pin is reviewed. Evidence gets none.

Standard library only; runs as `python3 -I`.
"""
from __future__ import annotations

import argparse
import base64
import bz2
import getpass
import gzip
import hashlib
import io
import json
import lzma
import marshal
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import unicodedata
import urllib.parse
import warnings
import zipfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

#: published artifacts that carry third-party software: installers, and container image layers / OCI layouts
INSTALLER_SUFFIXES = (".dmg", ".msi", ".exe", ".deb", ".appimage", ".rpm", ".snap", ".msix", ".pkg", ".image.tar", ".layer")
#: the only member-name extensions shown when locations are opaque
_SHOWN_EXTENSIONS = {"txt", "md", "json", "log", "yaml", "yml", "toml", "sig", "pub", "sh", "py", "js", "so", "dll", "exe", "gz", "zip", "tar", "xz", "zst", "html", "xml", "plist", "pem", "key"}
_ANNOTATIONS = re.compile(r"^(.*?)((?: \[(?:raw|member name|link target|tar header|zip comment|utf-16le strings|utf-16le|bootloader|file name|refused link)\])*)$", re.S)
NOTICE_NAMES = ("license", "license.md", "license.txt", "third_party_notices.txt", "third_party_notices.md")
LICENSE_PASSAGE_SHA256 = (   # the one authorship paragraph, in the two wordings the two lines carry
    "fc70f4a8cf2b91af7369853113d0f4e90ee8f2552c8e9b6e5d6eb248f7a5fdce",   # release/0.6.0
    "2779871e98be824aa27223fc1b12640560a2f4ed3a086de7ea14d503a5f4a350",   # main
)

ALLOWED_HOME_NAMES = {b"runner", b"runneradmin", b"runner~1", b"shared", b"public", b"default", b"linuxbrew", b"...", "…".encode()}
AUTOMATED_EMAILS = {b"noreply@anthropic.com", b"noreply@github.com", b"git@github.com"}
ALLOWED_EMAIL_DOMAIN = re.compile(rb"(?:^|\.)(?:users\.noreply\.github\.com|example\.(?:com|org|net)|example|invalid|test)$")
NOT_EMAIL_TLDS = {b"png", b"jpg", b"jpeg", b"gif", b"svg", b"webp", b"ico", b"icns", b"css", b"js", b"json", b"so", b"dylib", b"dll", b"pyd", b"py", b"md", b"txt", b"html"}
ALLOWED_HOSTS = {b"host.docker.internal", b"gateway.docker.internal", b"metadata.google.internal"}
#: account names that identify nobody: CI and service accounts. They are not used as identity terms and are allowed as file owners.
GENERIC_ACCOUNTS = {"runner", "runneradmin", "root", "admin", "administrator", "user", "ubuntu", "ec2-user", "docker", "build", "builder", "buildd",
                    "ci", "app", "node", "vscode", "nobody", "nogroup", "daemon", "wheel", "staff", "users", "adm", "circleci", "jenkins", "github"}

MAX_DEPTH = 8
MAX_MEMBER = 1 << 31            # 2 GiB for one decompressed member
MAX_TOTAL = 40 << 30            # 40 GiB expanded in one run: beyond this something is wrong (or a decompression bomb)

_NAME = rb"[A-Za-z0-9\x80-\xff][A-Za-z0-9._~\x80-\xff-]*"
_SLUG_NAME = rb"[A-Za-z0-9\x80-\xff][A-Za-z0-9._~\x80-\xff]*"                             # a slug ends the name at the next "-"


def _home_ok(m: re.Match, data: bytes) -> bool:
    raw = m.group(1)
    name = raw.rstrip(b".").lower() or raw
    if name in ALLOWED_HOME_NAMES or raw in ALLOWED_HOME_NAMES:
        return True
    return data[m.start(1): m.start(1) + 14].lower().startswith((b"default user", b"all users"))


def _ip_ok(m: re.Match, data: bytes) -> bool:
    return any(int(o) > 255 for o in m.group(0).split(b"."))


def _email_ok(m: re.Match, data: bytes, public: frozenset = frozenset()) -> bool:
    address = m.group(0).lower()
    _, _, domain = address.rpartition(b"@")
    if address in AUTOMATED_EMAILS or address in public or ALLOWED_EMAIL_DOMAIN.search(domain):
        return True
    return domain.rsplit(b".", 1)[-1] in NOT_EMAIL_TLDS


def _host_ok(m: re.Match, data: bytes) -> bool:
    return m.group(0).lower() in ALLOWED_HOSTS


def _owner_ok(value: bytes) -> bool:
    v = value.decode("latin-1").lower()
    return v in GENERIC_ACCOUNTS or v.startswith(("<", "_")) or v.isdigit() or v == "trustedinstaller"


def _ls_ok(m: re.Match, data: bytes) -> bool:
    return _owner_ok(m.group(1)) and _owner_ok(m.group(2))


#: rule id -> (pattern, "is this match allowed?")
GENERIC_RULES: dict[str, tuple[re.Pattern, object]] = {
    "home-path.macos": (re.compile(rb"/Users/+(" + _NAME + rb")"), _home_ok),
    "home-path.linux": (re.compile(rb"(?<![A-Za-z0-9_.-])/home/+(" + _NAME + rb")"), _home_ok),
    "home-path.windows": (re.compile(rb"(?:[A-Za-z]:(?:\\{1,4}|/{1,2})|(?<![A-Za-z0-9:\\])\\{1,4})[Uu][Ss][Ee][Rr][Ss](?:\\{1,4}|/{1,2})(" + _NAME + rb")"), _home_ok),
    "home-path.slug": (re.compile(rb"(?<=[/\\])-(?:Users|home)-(" + _SLUG_NAME + rb")"), _home_ok),
    "home-path.url-encoded": (re.compile(rb"%2[Ff](?:Users|home)%2[Ff](" + _NAME + rb")"), _home_ok),
    "identity.ls-owner": (re.compile(rb"(?m)^[ \t|>]*[-dlbcps][-rwxsStTl]{9}[@+.]?[ \t]+\d+[ \t]+([^\s]+)[ \t]+([^\s]+)[ \t]"), _ls_ok),
    "net.private-ip": (re.compile(
        rb"(?<![\w.])(?:10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}|169\.254(?:\.\d{1,3}){2}|"
        rb"100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.\d{1,3}){2})(?!\w|\.\d)"), _ip_ok),
    "net.private-ipv6": (re.compile(
        rb"(?i)(?<![\w:])(?:f[cd][0-9a-f]{2}|fe80)(?=:)(?:(?::[0-9a-f]{1,4}){0,6}::(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4}){0,6})?|(?::[0-9a-f]{1,4}){7})(?![\w:])"), None),
    "net.internal-host": (re.compile(
        rb"(?i)(?<![\w.%+@-])(?:[a-z0-9][a-z0-9-]{0,62}\.)+(?:local|lan|internal|intranet|corp|home\.arpa|ts\.net)(?![\w-]|\.\w|\()"), _host_ok),
    "pii.device-name": (re.compile(rb"\b[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*?-(?:MacBook(?:-Pro|-Air)?|MacBookPro|MacBookAir|Mac-mini|Mac-Studio|iMac|Mac-Pro)\b"), None),
    "pii.device-serial": (re.compile(
        rb"(?i)(?:serial number(?: \(system\))?|hardware uuid|IOPlatformSerialNumber|IOPlatformUUID|provisioning udid)[\"']?[ \t]*[:=][ \t]*[\"']?(?=[A-Z-]*\d)[A-Z0-9-]{8,}"), None),
    "pii.keychain-profile": (re.compile(rb"--keychain-profile(?:[ \t]+|=)[\"']?(?![<$\"'\-])[^\s\"']+"), None),
    "pii.email": (re.compile(rb"[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,24}(?![A-Za-z0-9-])"), _email_ok),
}
#: location strings are redacted with these before they are printed
_LOCATION_RULES = ("home-path.", "pii.email", "pii.device-name", "net.internal-host", "net.private-ip")

SECRET_RULES: dict[str, re.Pattern] = {
    "secret.github-token": re.compile(rb"(?<![A-Za-z0-9_])(?:(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})"),
    "secret.aws-access-key": re.compile(rb"(?<![A-Z0-9])(?:AKIA|ASIA)(?![0-9A-Z]{9}EXAMPLE)[0-9A-Z]{16}(?![A-Z0-9])"),
    "secret.aws-secret-key": re.compile(rb"(?i)aws_secret_access_key[\"']?[ \t]*[:=][ \t]*[\"']?(?![A-Za-z0-9/+]*EXAMPLEKEY)[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+])"),
    "secret.cloudflare-token": re.compile(
        rb"(?<![A-Za-z0-9_])(?:cfut|cfat|cfk)_[A-Za-z0-9]{40,}|(?i:(?:cloudflare|cf)_(?:api_)?(?:token|key))[\"']?[ \t]*[:=][ \t]*[\"']?(?=[A-Za-z_-]*\d)[A-Za-z0-9_-]{37,}|"
        rb"(?i:x-auth-key)[ \t]*:[ \t]*[0-9a-f]{37}"),
    "secret.api-key": re.compile(
        rb"(?<![A-Za-z0-9_-])(?:sk-(?:ant-|proj-)?(?=[A-Za-z_-]*\d)[A-Za-z0-9_-]{40,}|xox[baprs]-\d{8,}-[0-9A-Za-z-]{16,}|AIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])|"
        rb"(?:sk|rk)_live_[0-9A-Za-z]{20,}|npm_[A-Za-z0-9]{36}(?![A-Za-z0-9])|pypi-AgEIcHlwaS5vcmc[A-Za-z0-9_-]{50,})|AccountKey=[A-Za-z0-9+/]{60,}={0,2}"),
}
#: shapes that third-party documentation inside installers is full of; they apply to evidence only
EVIDENCE_SECRET_RULES: dict[str, re.Pattern] = {
    "secret.jwt": re.compile(rb"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    "secret.bearer-token": re.compile(rb"(?i)\bbearer[ \t]+(?=[A-Za-z._~+/-]*\d)[A-Za-z0-9._~+/-]{20,}={0,2}"),
    "secret.basic-auth": re.compile(rb"(?i)\bauthorization[\"']?[ \t]*:[ \t]*[\"']?basic[ \t]+[A-Za-z0-9+/]{16,}={0,2}"),
    "secret.password-in-url": re.compile(rb"(?i)\b[a-z][a-z0-9+.-]{1,20}://[^/\s:@\"'<>$%{}*]{1,64}:(?!\*+@)[^/\s:@\"'<>${}*]{3,128}@(?=[A-Za-z0-9\[])"),
}
_KEY_HEADER = rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
KEY_HEADER = re.compile(_KEY_HEADER)                                                     # evidence: the header alone is a finding
KEY_WITH_BODY = re.compile(_KEY_HEADER + rb"(?:\r?\n|\\r|\\n)+(?:[A-Za-z0-9-]+: [^\n]*\r?\n)*(?:\r?\n)*[A-Za-z0-9+/=]{40,}")   # installers, text members
_PYI_MAGIC = b"MEI\x0c\x0b\n\x0b\x0e"

#: literals every match of a rule contains, written in lower case. A rule is only run around the places where one of them occurs (a fast
#: byte search), because installers expand to gigabytes. Every rule has an entry (tests/test_privacy_scan.py); identity rules use their term.
ANCHORS: dict[str, tuple[bytes, ...]] = {
    "home-path.macos": (b"/users/",), "home-path.linux": (b"/home/",), "home-path.windows": (b"users",), "home-path.slug": (b"-users-", b"-home-"),
    "home-path.url-encoded": (b"%2fusers", b"%2fhome"), "identity.ls-owner": (b"r-", b"rw", b"--"),
    "net.private-ip": (b"10.", b"192.168.", b"172.", b"169.254.", b"100."), "net.private-ipv6": (b"fe80", b"fc", b"fd"),
    "net.internal-host": (b".local", b".lan", b".internal", b".intranet", b".corp", b".home.arpa", b".ts.net"),
    "pii.device-name": (b"-mac", b"-imac"), "pii.device-serial": (b"serial", b"uuid", b"udid"), "pii.keychain-profile": (b"--keychain-profile",),
    "pii.email": (b"@",),
    "secret.github-token": (b"ghp_", b"gho_", b"ghu_", b"ghs_", b"ghr_", b"github_pat_"), "secret.aws-access-key": (b"akia", b"asia"),
    "secret.aws-secret-key": (b"aws_secret_access_key",), "secret.cloudflare-token": (b"cfut_", b"cfat_", b"cfk_", b"cloudflare_", b"cf_", b"x-auth-key"),
    "secret.api-key": (b"sk-", b"xox", b"aiza", b"_live_", b"npm_", b"pypi-ag", b"accountkey="), "secret.private-key": (b"private key",),
    "secret.jwt": (b"eyj",), "secret.bearer-token": (b"bearer",), "secret.basic-auth": (b"basic",), "secret.password-in-url": (b"://",),
}
_BEFORE, _AFTER, _STEP = 512, 16384, 8192       # a match starting near a skipped anchor still has at least _AFTER - _STEP bytes of window


def anchor_spans(lower: bytes, anchors: tuple[bytes, ...]) -> list[tuple[int, int]]:
    """The merged windows around every occurrence of any anchor."""
    found = []
    for a in anchors:
        i = lower.find(a)
        while i >= 0:
            found.append((max(0, i - _BEFORE), i + _AFTER))
            i = lower.find(a, i + _STEP)
    merged: list[tuple[int, int]] = []
    for lo, hi in sorted(found):
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


class ConfigError(Exception):
    pass


def term_rule(term: str) -> re.Pattern:
    words = [re.escape(w.encode("utf-8")) for w in term.split()]                       # "Ann Example" also finds ann.example, AnnExample
    return re.compile(rb"(?<![A-Za-z0-9])(?:" + rb"[\s._+-]{0,3}".join(words) + rb")(?![A-Za-z0-9])", re.I)


def normalized(text: str) -> str:
    """Letters and digits only, lower case, without accents or URL encoding: how a name is recognised however a file spells it."""
    t = unicodedata.normalize("NFKD", urllib.parse.unquote(text))
    return "".join(c for c in t.casefold() if c.isalnum())


def denylist_from_environment(env: dict) -> list[str]:
    raw = env.get("PRIVACY_DENYLIST") or ""
    if not raw.strip():
        return []
    if raw.strip().startswith("b64:"):
        try:
            return base64.b64decode(raw.strip()[4:], validate=True).decode("utf-8").splitlines()
        except (ValueError, UnicodeDecodeError):
            raise ConfigError("PRIVACY_DENYLIST is not valid base64 text (the value is not shown)") from None
    if env.get("GITHUB_ACTIONS") == "true":
        raise ConfigError("under GitHub Actions PRIVACY_DENYLIST must be the single-line b64: form (privacy_scan.py encode-denylist): "
                          "a multi-line secret is not masked reliably. Nothing of the value is shown")
    return raw.splitlines()


def identity_rules(extra_files: list[str], env: dict, account: str | None, home: str | None) -> list[tuple[str, re.Pattern, str]]:
    """The run-time identity terms, as (rule id, pattern, term). Values stay in memory; they are never printed or written."""
    terms: list[str] = []
    files = list(extra_files)
    if env.get("PRIVACY_DENYLIST_FILE"):
        files.append(env["PRIVACY_DENYLIST_FILE"])
    for f in files:
        try:
            terms += Path(f).read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as e:
            raise ConfigError(f"a denylist file was named and cannot be read ({type(e).__name__})") from None
    terms += denylist_from_environment(env)
    rules: list[tuple[str, re.Pattern, str]] = []
    for t in (x.strip() for x in terms):
        if not t or t.startswith("#"):
            continue
        if len(t) < 3:
            raise ConfigError("a denylist term shorter than 3 characters would match almost anything; remove it")
        rules.append(("identity.denylist", term_rule(t), t))
    if account and len(account) >= 3 and account.lower() not in GENERIC_ACCOUNTS:
        rules.append(("identity.running-account", term_rule(account), account))
    if home and len(home) > 5:
        leaf = re.split(r"[\\/]", home.rstrip("\\/"))[-1].lower()
        if leaf not in GENERIC_ACCOUNTS:
            h = home.rstrip("\\/")
            rules.append(("identity.home-directory", re.compile(re.escape(h.encode()) + rb"(?![A-Za-z0-9])", re.I), h))
    return rules


def public_emails(env: dict) -> frozenset:
    out = set()
    for a in re.split(r"[\s,]+", env.get("PRIVACY_PUBLIC_EMAILS") or ""):
        if not a:
            continue
        if not re.fullmatch(r"[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,24}", a):
            raise ConfigError("PRIVACY_PUBLIC_EMAILS takes whole addresses only (no domains, no patterns)")
        out.add(a.lower().encode())
    return frozenset(out)


def license_passage(license_file: Path) -> bytes | None:
    """The one paragraph of LICENSE.md that is allowed in installers and notices, found by its pinned digest (never by a name)."""
    try:
        text = license_file.read_bytes().replace(b"\r\n", b"\n")
    except OSError:
        return None
    for para in re.split(rb"\n[ \t]*\n", text):
        p = para.strip(b"\n")
        if hashlib.sha256(p).hexdigest() in LICENSE_PASSAGE_SHA256:
            return p
    return None


_PASSAGE_OPENING = b"All authoring commits in this repository"             # the paragraph's first words; they name nobody


def without_licence_passage(data: bytes) -> bytes:
    """`data` with every copy of the pinned authorship paragraph blanked (line count kept). A copy counts only as a whole paragraph whose
    sha256 is pinned, in either wording: an installer built from one line is scanned from a checkout of the other."""
    if _PASSAGE_OPENING not in data:
        return data
    text = data.replace(b"\r\n", b"\n")
    spans, i = [], text.find(_PASSAGE_OPENING)
    while i >= 0:
        if i == 0 or text[i - 2:i] == b"\n\n":
            end = text.find(b"\n\n", i, i + 4096)
            paragraph = text[i:end if end >= 0 else min(len(text), i + 4096)].rstrip(b"\n")
            if hashlib.sha256(paragraph).hexdigest() in LICENSE_PASSAGE_SHA256:
                spans.append((i, i + len(paragraph)))
        i = text.find(_PASSAGE_OPENING, i + 1)
    if not spans:
        return data
    out, last = [], 0
    for lo, hi in spans:
        out += [text[last:lo], b"\n" * text.count(b"\n", lo, hi)]
        last = hi
    return b"".join(out) + text[last:]


class Scanner:
    def __init__(self, identities: list[tuple[str, re.Pattern, str]], passage: bytes | None = None, require_open: bool = False,
                 public: frozenset = frozenset()):
        self.identities = identities
        self.passage = passage
        self.require_open = require_open
        self.public = public
        self.findings: dict[tuple[str, str, int], int] = {}
        #: with private terms loaded, no member name is ever printed
        self.private = any(rule == "identity.denylist" for rule, _, _ in identities)
        self.fragments: set[str] = set()
        for _, _, term in identities:
            leaf = re.split(r"[\\/]", term.rstrip("\\/"))[-1] if ("/" in term or "\\" in term) else term
            self.fragments.update(f for f in [normalized(leaf), *(normalized(w) for w in re.split(r"[\s._+@-]+", leaf))] if len(f) >= 4 or f == normalized(leaf))
        self.fragments.discard("")
        self._member_ids: dict[str, int] = {}
        self.not_opened: list[str] = []
        self.files = 0
        self.members = 0
        self.expanded = 0

    def _allowed(self, allowed, m: re.Match, data: bytes) -> bool:
        if allowed is None:
            return False
        return allowed(m, data, self.public) if allowed is _email_ok else allowed(m, data)

    # ------------------------------------------------------------------------------------------------------------ reporting
    def _names_someone(self, text: str) -> bool:
        n = normalized(text.encode("utf-8", "replace").decode("utf-8", "replace"))
        return any(f in n for f in self.fragments)

    def _hide(self, text: str) -> str:
        """Take the identifying parts out of a location "published-file!member!member [annotation]"."""
        out = []
        for index, part in enumerate(text.split("!")):
            base, annotation = _ANNOTATIONS.match(part).groups()
            if self.private and index and base != "decompressed":
                number = self._member_ids.setdefault(base, len(self._member_ids) + 1)
                ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
                base = f"member-{number}" + (f".{ext}" if ext in _SHOWN_EXTENSIONS else "")
            elif self._names_someone(base):
                if index:
                    base = "/".join("[redacted]" if self._names_someone(c) else c for c in re.split(r"[\\/]", base))
                    if self._names_someone(base):
                        base = "[redacted]"
                else:
                    base = f"file-{self.files}"
            out.append(base + annotation)
        return "!".join(out)

    def safe(self, text: str) -> str:
        """A location with every identity and home path taken out, so a report can be printed in a public log."""
        b = self._hide(text).encode("utf-8", "surrogateescape")
        for _, r, _t in self.identities:
            b = r.sub(b"[redacted]", b)
        for rule, (r, allowed) in GENERIC_RULES.items():
            if rule.startswith(_LOCATION_RULES):
                data = b
                b = r.sub(lambda m: m.group(0) if self._allowed(allowed, m, data) else b"[redacted]", data)
        for r in list(SECRET_RULES.values()) + list(EVIDENCE_SECRET_RULES.values()):
            b = r.sub(b"[redacted]", b)
        return "".join(c if c.isprintable() else "?" for c in b.decode("utf-8", "replace"))[:300]

    def add(self, rule: str, where: str, line: int = 0, count: int = 1) -> None:
        key = (rule, self.safe(where), line)
        self.findings[key] = self.findings.get(key, 0) + count

    def unscannable(self, where: str, why: str) -> None:
        self.add("unscannable." + why, where)

    # ------------------------------------------------------------------------------------------------------------ rules
    def _matches(self, rule: str, pattern: re.Pattern, allowed, data: bytes, lower: bytes, anchors: tuple, where: str, lines: bool) -> None:
        pos, line = 0, 1
        for lo, hi in anchor_spans(lower, anchors):
            for m in pattern.finditer(data, lo, min(hi, len(data))):
                if self._allowed(allowed, m, data):
                    continue
                if lines:
                    line += data.count(b"\n", pos, m.start())
                    pos = m.start()
                self.add(rule, where, line if lines else 0)

    def apply(self, data: bytes, where: str, profile: str, licence_ok: bool, text: bool, only_identity: bool = False) -> None:
        lower = data.lower()
        ident, ident_lower = data, lower
        if licence_ok and self.passage:                      # the allowance exists only while LICENSE.md carries a pinned wording
            ident = without_licence_passage(data)
            if ident is not data:
                ident_lower = ident.lower()
        for rule, r, term in self.identities:
            self._matches(rule, r, None, ident, ident_lower, (term.split()[0].encode("utf-8").lower(),), where, text)
        if only_identity:
            return

        def check(rule, pattern, allowed=None):
            self._matches(rule, pattern, allowed, data, lower, ANCHORS[rule], where, text)

        for rule, r in SECRET_RULES.items():
            check(rule, r)
        if profile == "installer":
            if text:
                check("secret.private-key", KEY_WITH_BODY)
            return
        check("secret.private-key", KEY_HEADER)
        for rule, r in EVIDENCE_SECRET_RULES.items():
            check(rule, r)
        for rule, (r, allowed) in GENERIC_RULES.items():
            check(rule, r, allowed)

    def apply_all_encodings(self, data: bytes, where: str, profile: str, licence_ok: bool) -> bool:
        """Apply the rules to the bytes and to the UTF-16 text in them. Returns True when the data is text."""
        if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
            try:
                decoded = data.decode("utf-16").encode("utf-8")
            except UnicodeError:
                decoded = None
            if decoded is not None and b"\x00" not in decoded:
                self.apply(decoded, where, profile, licence_ok, text=True)
                return True
        text = b"\x00" not in data
        self.apply(data, where, profile, licence_ok, text=text)
        if not text:
            # UTF-16LE strings inside binaries (Windows paths in particular): every run of ASCII characters stored two bytes wide
            runs = [m.group(0)[::2] for m in re.finditer(rb"(?:[\t\r\n\x20-\x7e]\x00){6,}", data)]
            if runs:
                self.apply(b"\n".join(runs), where + " [utf-16le strings]", profile, licence_ok, text=False)
            for rule, _r, term in self.identities:                                      # non-ASCII identity terms
                if not term.isascii() and term.encode("utf-16-le") in data:
                    self.add(rule, where + " [utf-16le]")
        return text

    # ------------------------------------------------------------------------------------------------------------ walking
    def member(self, data: bytes, where: str, name: str, profile: str, depth: int) -> None:
        self.members += 1
        self.expanded += len(data)
        if self.expanded > MAX_TOTAL or len(data) > MAX_MEMBER:
            self.unscannable(where, "too-large")
            return
        leaf = re.split(r"[\\/!]", name)[-1].lower()
        licence_ok = profile == "installer" or leaf in NOTICE_NAMES
        if depth > MAX_DEPTH:
            self.unscannable(where, "nested-too-deep")
            return
        if profile == "installer" and depth == 0:                                        # the published installer file itself
            self.open_installer(data, where, leaf)
            return
        kind = sniff(data, leaf)
        if kind == "misnamed":
            # evidence: what claims to be an archive and cannot be opened is a failure. Inside installers it is a third-party plain file with
            # such a name (dpkg keeps "builtins.7.gz" as a text record): it is read as the ordinary file it is, with the installer rules.
            kind = None if profile == "installer" else "unsupported"
        if kind:
            # the container's own bytes: comments, headers and anything appended are seen by the identity rules
            self.apply(data, where + " [raw]", profile, licence_ok, text=False, only_identity=True)
            try:
                getattr(self, "open_" + kind)(data, where, profile, depth)
            except Exception as e:  # noqa: BLE001 - any failure to open is a finding or a NOT OPENED, never silence
                self.cannot_open(where, profile, f"corrupt-or-unsupported-{kind}-{type(e).__name__}")
            return
        if _PYI_MAGIC in data and self.open_pyinstaller(data, where, profile, depth):
            self.apply(data, where + " [raw]", profile, licence_ok, text=False, only_identity=True)
            return
        text = self.apply_all_encodings(data, where, profile, licence_ok)
        if not text and profile == "evidence":
            self.unscannable(where, "unknown-binary")

    def named(self, name: str, where: str, profile: str) -> None:
        self.apply(name.encode("utf-8", "surrogateescape"), where + " [member name]", profile, False, text=False)

    def cannot_open(self, where: str, profile: str, why: str) -> None:
        if profile == "evidence":
            self.unscannable(where, why.lower())
            return
        self.not_opened.append(f"{self.safe(where)}: {why}")                            # `why` holds an exception TYPE at most
        if self.require_open:
            self.unscannable(where, "installer-not-opened")

    def open_zip(self, data, where, profile, depth):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if z.comment:
                self.apply(z.comment, where + " [zip comment]", profile, False, text=False)
            for info in z.infolist():
                at = f"{where}!{info.filename}"
                self.named(info.filename, at, profile)
                if info.comment:
                    self.apply(info.comment, at + " [zip comment]", profile, False, text=False)
                if info.is_dir():
                    continue
                if info.flag_bits & 1:
                    self.cannot_open(at, profile, "encrypted-zip-member")
                    continue
                if info.file_size > MAX_MEMBER:
                    self.unscannable(at, "too-large")
                    continue
                self.member(z.read(info), at, info.filename, profile, depth + 1)

    def open_tar(self, data, where, profile, depth):
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as t:
            count = 0
            for mi in t:
                count += 1
                at = f"{where}!{mi.name}"
                self.named(mi.name, at, profile)
                if mi.linkname:
                    self.named(mi.linkname, at + " [link target]", profile)
                # the owner of a file on the build machine is that machine's account name
                if profile == "evidence" or depth <= 2:
                    for owner in (mi.uname, mi.gname):
                        if owner and not _owner_ok(owner.encode("utf-8", "surrogateescape")):
                            self.add("identity.archive-owner", at)
                            break
                header = f"{mi.uname}\n{mi.gname}\n{json.dumps(mi.pax_headers)}".encode("utf-8", "surrogateescape")
                self.apply(header, at + " [tar header]", profile, False, text=False, only_identity=True)
                if mi.isfile():
                    if mi.size > MAX_MEMBER:
                        self.unscannable(at, "too-large")
                        continue
                    self.member(t.extractfile(mi).read(), at, mi.name, profile, depth + 1)
            if not count and data.strip(b"\x00"):
                raise tarfile.TarError("no member could be read")

    def _stream(self, decompressed: bytes, where: str, profile: str, depth: int):
        name = re.sub(r"\.(gz|xz|bz2|zst|tgz)$", "", re.split(r"[\\/!]", where)[-1])
        self.member(decompressed, where + "!decompressed", name, profile, depth + 1)

    def open_gzip(self, data, where, profile, depth):
        if len(data) > 10 and data[3] == 8:                                             # the gzip header may keep the original file name
            self.named(data[10:data.index(b"\x00", 10)].decode("latin-1"), where, profile)
        self._stream(gzip.decompress(data), where, profile, depth)

    def open_xz(self, data, where, profile, depth):
        self._stream(lzma.decompress(data), where, profile, depth)

    def open_bzip2(self, data, where, profile, depth):
        self._stream(bz2.decompress(data), where, profile, depth)

    def open_zstd(self, data, where, profile, depth):
        try:
            from compression import zstd                                                # Python 3.14+
            out = zstd.decompress(data)
        except ImportError:
            tool = shutil.which("zstd")
            if not tool:
                raise RuntimeError("no zstd decoder") from None
            q = subprocess.run([tool, "-dc"], input=data, capture_output=True, timeout=1800)
            if q.returncode:
                raise RuntimeError("zstd failed") from None
            out = q.stdout
        self._stream(out, where, profile, depth)

    def open_ar(self, data, where, profile, depth):
        pos, count = 8, 0
        while pos + 60 <= len(data):
            header = data[pos:pos + 60]
            if header[58:60] != b"`\n":
                raise ValueError("bad ar header")
            name = header[:16].decode("latin-1").rstrip().rstrip("/")
            size = int(header[48:58].decode("ascii").strip())
            if pos + 60 + size > len(data):
                raise ValueError("truncated ar member")
            self.named(name, where, profile)
            self.member(data[pos + 60:pos + 60 + size], f"{where}!{name}", name, profile, depth + 1)
            pos += 60 + size + (size & 1)
            count += 1
        if not count:
            raise ValueError("empty ar archive")

    def open_unsupported(self, data, where, profile, depth):
        raise RuntimeError("no reader for this archive format")

    def open_pyinstaller(self, data: bytes, where: str, profile: str, depth: int) -> bool:
        """A PyInstaller one-file executable: its entries are zlib streams, so a byte search of the executable sees nothing."""
        i = data.rfind(_PYI_MAGIC)
        try:
            pkg_len, toc_pos, toc_len, _ = struct.unpack_from("!IIII", data, i + 8)
            start = i + 88 - pkg_len
            if pkg_len <= 0 or start < 0 or toc_len <= 0 or start + toc_pos + toc_len > len(data):
                return False
            toc, k, entries = data[start + toc_pos: start + toc_pos + toc_len], 0, []
            while k < len(toc):
                el, dp, dl, _ul, compressed, _tc = struct.unpack_from("!IIIIBc", toc, k)
                if el < 18:
                    return False
                entries.append((toc[k + 18:k + el].split(b"\0")[0].decode("utf-8", "replace"), data[start + dp:start + dp + dl], compressed))
                k += el
        except (struct.error, ValueError):
            return False
        for name, raw, compressed in entries:
            at = f"{where}!{name}"
            try:
                blob = zlib.decompress(raw) if compressed == 1 else raw
                if blob[:4] == b"PYZ\0":
                    table = marshal.loads(blob[struct.unpack_from("!I", blob, 8)[0]:])   # plain data: (name, (type, position, length))
                    for module, (_, pos, length) in (table.items() if isinstance(table, dict) else table):
                        body = zlib.decompress(blob[pos:pos + length]) if length else b""
                        self.members += 1
                        self.apply_all_encodings(body, f"{at}!{module}", profile, profile == "installer")
                else:
                    self.member(blob, at, name, profile, depth + 1)
            except Exception as e:  # noqa: BLE001
                self.cannot_open(at, profile, "pyinstaller-entry-" + type(e).__name__)
        self.apply_all_encodings(data[:start], where + " [bootloader]", profile, profile == "installer")
        return bool(entries)

    # ------------------------------------------------------------------------------------------------------------ installers
    def open_installer(self, data: bytes, where: str, leaf: str) -> None:
        self.apply_all_encodings(data, where + " [raw]", "installer", True)
        if sniff(data, leaf) in ("ar", "zip", "tar", "gzip", "xz"):                      # a .deb, .msix: no external tool needed
            try:
                getattr(self, "open_" + sniff(data, leaf))(data, where, "installer", 0)
            except Exception as e:  # noqa: BLE001
                self.cannot_open(where, "installer", "corrupt-" + type(e).__name__)
            return
        with tempfile.TemporaryDirectory(prefix="privacy-scan-") as t:
            src = Path(t) / ("input" + os.path.splitext(leaf)[1])
            out = Path(t) / "out"
            out.mkdir()
            src.write_bytes(data)
            links: list[str] = []
            try:
                opened = extract_installer(src, out, leaf, data, links)
            except Exception as e:  # noqa: BLE001
                self.cannot_open(where, "installer", "extraction-" + type(e).__name__)
                return
            if not opened:
                self.cannot_open(where, "installer", "no tool here could open this installer")
                return
            for link in links:
                self.named(link, where + " [refused link]", "installer")
            self.walk_extracted(opened, where)

    def walk_extracted(self, base: Path, where: str) -> None:
        for root, dirs, files in os.walk(base):
            for n in sorted(dirs + files):
                p = Path(root) / n
                rel = p.relative_to(base).as_posix()
                at = f"{where}!{rel}"
                self.named(rel, at, "installer")
                if p.is_symlink():
                    self.named(os.readlink(p), at + " [link target]", "installer")
                elif p.is_file():
                    try:
                        blob = p.read_bytes()
                    except OSError as e:
                        self.cannot_open(at, "installer", "unreadable-" + type(e).__name__)
                        continue
                    self.member(blob, at, rel, "installer", 1)

    # ------------------------------------------------------------------------------------------------------------ entry points
    def scan_file(self, path: Path, label: str) -> None:
        self.files += 1
        profile = "installer" if label.lower().endswith(INSTALLER_SUFFIXES) else "evidence"
        self.apply(label.encode("utf-8", "surrogateescape"), label + " [file name]", profile, False, text=False)
        if path.is_symlink() or not path.is_file():
            self.unscannable(label, "not-a-regular-file")
            return
        try:
            data = path.read_bytes()
        except (OSError, MemoryError) as e:
            self.unscannable(label, "unreadable-" + type(e).__name__.lower())
            return
        try:
            self.member(data, label, label, profile, 0)
        except Exception as e:  # noqa: BLE001 - the type only: a message can quote the content
            self.unscannable(label, "scanner-error-" + type(e).__name__.lower())

    def scan_path(self, path: Path) -> None:
        """A file, or every file under a directory. Labels are relative to the argument, so the local path of the checkout is not reported."""
        if path.is_dir() and not path.is_symlink():
            found = sorted(p for p in path.rglob("*") if p.is_symlink() or not p.is_dir())
            if not found:
                self.unscannable(path.name or "directory", "empty-directory")
            for p in found:
                self.scan_file(p, p.relative_to(path).as_posix())
        else:
            self.scan_file(path, path.name)

    def report(self) -> dict:
        return {"schema": "redevops.privacy-scan/1", "files": self.files, "members": self.members,
                "findings": [{"rule": r, "location": w, "line": n, "count": c} for (r, w, n), c in sorted(self.findings.items())],
                "installers_not_opened": self.not_opened}


def sniff(data: bytes, leaf: str) -> str | None:
    if data[:4] in (b"PK\x03\x04", b"PK\x05\x06"):
        return "zip"
    if data[:3] == b"\x1f\x8b\x08":
        return "gzip"
    if data[:6] == b"\xfd7zXZ\x00":
        return "xz"
    if data[:3] == b"BZh" and data[4:10] == b"1AY&SY":
        return "bzip2"
    if data[:4] == b"\x28\xb5\x2f\xfd":
        return "zstd"
    if data[:8] == b"!<arch>\n" and not leaf.endswith((".a", ".lib")):
        return "ar"
    if data[257:262] == b"ustar":
        return "tar"
    if data[:6] in (b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07"):
        return "unsupported"
    if leaf.endswith((".zip", ".whl", ".tar", ".tgz", ".gz", ".xz", ".zst", ".bz2", ".7z")) and data:
        return "misnamed"                                                                # named like an archive, and not one we recognise
    return None


def _run(*args: str) -> bool:
    try:
        return subprocess.run(args, capture_output=True, timeout=1800).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _file_count(d: Path) -> int:
    return sum(len(f) for _, _, f in os.walk(d))


_REFUSED_LINK = re.compile(r"^ERROR: Dangerous (?:symbolic )?link path was ignored : (.*?) : (.*)$", re.M)


def refused_links(returncode: int, output: str) -> list[str] | None:
    """What a 7-Zip run left out. []: nothing. A list: only links it refused to create (a disk image's usual /Applications shortcut), as
    "name : target", for the caller to scan. None: anything else went wrong, and the container does NOT count as opened."""
    if returncode == 0:
        return []
    links = _REFUSED_LINK.findall(output)
    errors = [ln for ln in output.splitlines() if ln.startswith("ERROR")]
    counted = re.search(r"^Sub items Errors: (\d+)", output, re.M)
    if returncode == 2 and links and len(errors) == len(links) and counted and int(counted.group(1)) == len(links):
        return [f"{name} : {target}" for name, target in links]
    return None


def _seven(*args: str) -> list[str] | None:
    try:
        q = subprocess.run(args, capture_output=True, timeout=1800)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return refused_links(q.returncode, (q.stdout + b"\n" + q.stderr).decode("utf-8", "replace"))


def extract_installer(src: Path, out: Path, leaf: str, data: bytes, links: list[str]) -> Path | None:
    """Unpack an installer with whatever tool is present. None: it could not be opened (never a silent success). `links` receives
    the links a tool refused to create."""
    seven = shutil.which("7zz") or shutil.which("7z")
    if leaf.endswith(".dmg") and sys.platform == "darwin" and shutil.which("hdiutil"):
        mnt = out.parent / "mnt"
        mnt.mkdir()
        if _run("hdiutil", "attach", "-readonly", "-nobrowse", "-noverify", "-noautoopen", "-mountpoint", str(mnt), str(src)):
            try:
                shutil.copytree(mnt, out / "image", symlinks=True, ignore=shutil.ignore_patterns(".fseventsd", ".Trashes"))
            finally:
                _run("hdiutil", "detach", str(mnt), "-quiet")
            return out
        return None
    if leaf.endswith(".msi") and shutil.which("msiextract"):
        return out if _run("msiextract", "-C", str(out), str(src)) and _file_count(out) else None
    if leaf.endswith((".appimage", ".snap")):
        for off in [m.start() for m in re.finditer(rb"hsqs", data)][:8]:
            sq = src.with_name("filesystem.squashfs")
            sq.write_bytes(data[off:])
            shutil.rmtree(out, ignore_errors=True)
            out.mkdir()
            if shutil.which("unsquashfs"):
                if _run("unsquashfs", "-no-progress", "-f", "-d", str(out / "root"), str(sq)) and _file_count(out):
                    return out
            elif seven:
                left_out = _seven(seven, "x", "-y", "-snl", "-o" + str(out), str(sq))
                if left_out is not None and _file_count(out):
                    links += left_out
                    return out
        return None
    if seven and leaf.endswith((".exe", ".msi", ".rpm", ".msix", ".pkg", ".dmg")):
        left_out = _seven(seven, "x", "-y", "-o" + str(out), str(src))
        names = [f for _, _, fs in os.walk(out) for f in fs]
        # any executable "extracts" to its PE sections (.text, .rsrc ...): that is not an opened installer
        if left_out is None or not any(not n.startswith((".", "[")) for n in names):
            return None
        links += left_out
        return out
    return None


def build_scanner(denylist: list[str], license_file: Path, require_open: bool, env: dict | None = None,
                  account: str | None = None, home: str | None = None) -> Scanner:
    own = env is None
    env = dict(os.environ) if own else env
    if account is None:
        try:
            account = getpass.getuser()
        except Exception:  # noqa: BLE001
            account = ""
    if home is None:
        home = os.path.expanduser("~")
        home = "" if home == "~" else home
    scanner = Scanner(identity_rules(denylist, env, account, home), license_passage(license_file), require_open, public_emails(env))
    if own:
        for name in ("PRIVACY_DENYLIST", "PRIVACY_DENYLIST_FILE"):                    # no tool started later inherits them
            os.environ.pop(name, None)
    return scanner


def require_denylist(scanner: Scanner) -> None:
    if not scanner.private:
        raise ConfigError("no private denylist was supplied and one is required here (PRIVACY_DENYLIST or PRIVACY_DENYLIST_FILE)")


class _QuietParser(argparse.ArgumentParser):
    def error(self, message):                       # argparse would quote the offending argument: it could be a term typed in the wrong place
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: usage error (the arguments are not repeated; see --help)\n")


def encode_denylist(path: Path) -> int:
    if sys.stdout.isatty() or os.environ.get("GITHUB_ACTIONS") == "true":
        print("privacy scan: encode-denylist writes only into a pipe, never to a terminal or a CI log:\n"
              "  privacy_scan.py encode-denylist FILE | gh secret set PRIVACY_DENYLIST", file=sys.stderr)
        return 2
    identity_rules([str(path)], {}, "", "")                                            # the same validation the scan applies
    sys.stdout.write("b64:" + base64.b64encode(path.read_bytes()).decode("ascii"))
    return 0


def print_report(s: Scanner) -> int:
    for (rule, where, line), count in sorted(s.findings.items()):
        print(f"FINDING {rule}  {where}{':' + str(line) if line else ''}  (x{count})")
    for n in s.not_opened:
        print(f"NOT OPENED {n}")
    total = sum(s.findings.values())
    print(f"privacy scan: {s.files} files, {s.members} members, {total} findings, {len(s.not_opened)} installer containers not opened, "
          f"{len(s.identities)} run-time identity terms -> {'REFUSED' if total or not s.files else 'PASS'}")
    return 1 if total or not s.files else 0


def _command(argv) -> int:
    ap = _QuietParser(prog="privacy_scan.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True, parser_class=_QuietParser)
    enc = sub.add_parser("encode-denylist")
    enc.add_argument("file", type=Path)
    sc = sub.add_parser("scan")
    sc.add_argument("paths", nargs="+", type=Path)
    st = sub.add_parser("stage")
    st.add_argument("--into", type=Path, required=True)
    st.add_argument("files", nargs="+")
    for p in (sc, st):
        p.add_argument("--denylist", action="append", default=[])
        p.add_argument("--license-file", type=Path, default=ROOT / "LICENSE.md")
        p.add_argument("--require-open", action="store_true", help="an installer whose contents cannot be opened is a failure")
        p.add_argument("--require-denylist", action="store_true", help="refuse to run without a private denylist")
        p.add_argument("--json", type=Path)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "encode-denylist":
            return encode_denylist(a.file)
        s = build_scanner(a.denylist, a.license_file, a.require_open)
        if a.require_denylist:
            require_denylist(s)
    except ConfigError as e:
        print(f"privacy scan: misconfigured: {e}", file=sys.stderr)
        return 2
    plan: list[tuple[str, Path]] = []
    if a.cmd == "scan":
        for p in a.paths:
            s.scan_path(p)
    else:
        for arg in a.files:
            name, eq, src = arg.partition("=")
            if not eq or os.sep in name or "/" in name:
                name, src = "", arg
            source = Path(src)
            published = (name or source.name).replace(" ", ".")                          # GitHub publishes spaces as dots
            if published in [x[0] for x in plan] or published in ("", ".", ".."):
                print("privacy scan: two files would be published under one name", file=sys.stderr)
                return 2
            plan.append((published, source))
            s.scan_file(source, published)
        if a.into.exists() and any(a.into.iterdir()):
            print("privacy scan: --into must be a new or empty directory", file=sys.stderr)
            return 2
    if a.json:                                      # before the verdict: a report that cannot be written must not follow a printed PASS
        a.json.write_text(json.dumps(s.report(), indent=1) + "\n", encoding="utf-8")
    rc = print_report(s)
    if a.cmd == "stage":
        if rc:
            print("nothing was staged")
            return rc
        a.into.mkdir(parents=True, exist_ok=True)
        for published, source in plan:
            shutil.copyfile(source, a.into / published)
        print(f"staged {len(plan)} files")
    return rc


def _type_only(kind) -> None:
    print(f"privacy scan: internal error ({kind.__name__}); the check did not complete -> REFUSED (no detail is printed: an error text can "
          "quote a path or a name)", file=sys.stderr)


def main(argv=None) -> int:
    """Every way out of the check is controlled: nothing that went wrong may describe what it was looking at."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            return _command(argv)
        except (SystemExit, KeyboardInterrupt):
            raise
        except BaseException as e:  # noqa: BLE001
            _type_only(type(e))
            return 2


if __name__ == "__main__":
    sys.excepthook = lambda kind, value, trace: _type_only(kind)
    sys.unraisablehook = lambda unraisable: None
    sys.exit(main())
