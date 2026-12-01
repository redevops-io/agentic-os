#!/usr/bin/env python3
"""Prove, with synthetic identities only, that the privacy gate refuses a hit and that its output reveals nothing.

  privacy_selftest.py run --seed S                every case below, through the real command line
  privacy_selftest.py demo-hit --seed S           the gate over a synthetic hit, exactly as a publication step runs it: EXITS 1, failing the job
  privacy_selftest.py check-log --seed S FILE     read a downloaded job log and report whether any synthetic value is in it

The synthetic names, host and addresses are derived from --seed at run time (CI passes the run id), so none of them is written anywhere in
the repository and a log can be checked afterwards. Both mechanisms are exercised: the private denylist (identity terms, as the single-line
secret form) and PRIVACY_PUBLIC_EMAILS (allowed addresses). Leak routes exercised: matched text, a published file name and archive member
names that contain a term, a corrupt archive, an unreadable file, a real unexpected exception, configuration errors, a usage error, the
environment of the tools the gate starts, and a shell running the gate with xtrace on.

This script never prints a synthetic value, and it prints the gate's output only after checking that output is clean. Standard library only.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True
import privacy_scan  # noqa: E402

GATE = HERE / "privacy_scan.py"


class Synthetic:
    """Made-up identities. Nothing here is a literal: every value is derived from the seed."""

    def __init__(self, seed: str):
        h = lambda tag, n=8: hashlib.sha256(f"{seed}|{tag}".encode()).hexdigest()[:n]
        letters = lambda tag, n=7: "".join(chr(ord("a") + int(c, 16)) for c in h(tag, n))
        self.account = "zq" + letters("account")
        self.first, self.last = "Q" + letters("first", 6), "V" + letters("last", 7)
        self.host = f"{letters('host', 6)}-box-{h('hostn', 4)}"
        self.email = f"{letters('local', 6)}.{letters('local2', 6)}@{letters('domain', 8)}.net"
        self.public_email = f"{letters('team', 6)}@{letters('orgdomain', 9)}.org"

    @property
    def denylist_text(self) -> str:
        return f"# synthetic\n{self.account}\n{self.first} {self.last}\n{self.host}\n"

    @property
    def secret_form(self) -> str:
        return "b64:" + base64.b64encode(self.denylist_text.encode()).decode()

    def forbidden(self) -> list[str]:
        """Strings that must not appear in any output, compared letters-and-digits only so no spelling slips through."""
        words = [self.account, self.first, self.last, self.first + self.last, self.host, self.host.split("-")[0],
                 self.email, self.email.split("@")[0], self.email.split("@")[1], self.public_email]
        return sorted({privacy_scan.normalized(w) for w in words} | {privacy_scan.normalized(self.secret_form[4:])})

    def leaks(self, text: str) -> int:
        n = privacy_scan.normalized(text)
        return sum(f in n for f in self.forbidden())


def zip_of(members: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return out.getvalue()


def deb_of(members: dict[str, bytes]) -> bytes:
    tar = io.BytesIO()
    with tarfile.open(fileobj=tar, mode="w:gz") as t:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size, info.uname, info.gname = len(data), "root", "root"
            t.addfile(info, io.BytesIO(data))
    body = tar.getvalue()
    head = f"{'data.tar.gz':<16}{0:<12}{0:<6}{0:<6}{100644:<8}{len(body):<10}`\n".encode()
    return b"!<arch>\n" + head + body + (b"\n" if len(body) % 2 else b"")


def gate(args: list[str], env: dict) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-I", str(GATE), *args], capture_output=True, text=True, env=env, timeout=600)


def environment(s: Synthetic, **extra) -> dict:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GITHUB_ACTIONS": "true", "PRIVACY_DENYLIST": s.secret_form}
    env.update(extra)
    return {k: v for k, v in env.items() if v is not None}


def cases(s: Synthetic, d: Path):
    """(name, files or raw arguments, environment, expected exit, text the output must contain)."""
    def f(name: str, data: bytes | str) -> str:
        p = d / hashlib.sha256((name + str(len(list(d.iterdir())))).encode()).hexdigest()[:10]
        p.mkdir()
        q = p / name
        q.write_bytes(data.encode() if isinstance(data, str) else data)
        return str(q)

    base = environment(s)
    scan = lambda path, *more: ["scan", path, *more]
    clean = "ledger: <home>/ledger\nbuilt by <user>\n"
    yield "negative: clean evidence passes", scan(f("clean.txt", clean), "--require-denylist"), base, 0, "PASS"
    yield "negative: a term inside a longer word is not a hit", scan(f("word.txt", f"x{s.account}x\n")), base, 0, "PASS"
    yield "denylist: the account in text", scan(f("a.txt", f"signed by {s.account} here\n")), base, 1, "identity.denylist"
    yield "denylist: the host name, other case", scan(f("h.txt", f"on {s.host.upper()}\n")), base, 1, "identity.denylist"
    yield "denylist: a two-word name written joined and dotted", scan(f("n.txt", f"{s.first}.{s.last} and {(s.first + s.last).lower()}\n")), base, 1, "identity.denylist"
    yield "denylist: a published file named after a person", scan(f(f"notes-{s.account}.txt", "nothing\n")), base, 1, "identity.denylist"
    yield "denylist: archive members named after a person", scan(f("m.zip", zip_of({f"home/{s.first}-{s.last}/{s.host}.log": f"{s.account}\n".encode(),
                                                                                    f"{s.first}_{s.last}.bin": b"\x00\x01"}))), base, 1, "member-"
    yield "denylist: inside an installer", ["scan", f("app.deb", deb_of({f"usr/share/{s.account}/{s.host}": f"by {s.account}".encode()}))], base, 1, "identity.denylist"
    broken = zip_of({f"{s.account}/{s.last}.txt": b"x" * 400})
    yield "error: a corrupt archive with a member named after a person", scan(f("broken.zip", broken[:len(broken) // 2])), base, 1, "unscannable."
    locked = f(f"{s.last}.txt", "x\n")
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        os.chmod(locked, 0)
        yield "error: an unreadable file named after a person", scan(locked), base, 1, "unscannable."
    yield "error: a real unexpected exception whose message holds a term", scan(f("ok.txt", clean), "--json", str(d / s.account / s.host / "r.json")), base, 2, "internal error"
    yield "error: a denylist file that cannot be read", scan(f("ok2.txt", clean), "--denylist", str(d / s.account)), base, 2, "misconfigured"
    yield "error: a usage error that repeats nothing", ["scan", f("ok3.txt", clean), f"--{s.account}={s.email}"], base, 2, "usage error"
    yield "error: a malformed secret", scan(f("ok4.txt", clean)), environment(s, PRIVACY_DENYLIST="b64:" + s.account + "!!"), 2, "not valid base64"
    yield "error: a multi-line secret is refused in CI", scan(f("ok5.txt", clean)), environment(s, PRIVACY_DENYLIST=s.denylist_text), 2, "single-line"
    yield "error: a required denylist is missing", scan(f("ok6.txt", clean), "--require-denylist"), environment(s, PRIVACY_DENYLIST=None), 2, "required"
    # the public address mechanism, positive and negative
    contact = f("contact.txt", f"write to {s.public_email}\n")
    yield "emails: a published contact is allowed when the variable names it", scan(contact), environment(s, PRIVACY_PUBLIC_EMAILS=s.public_email), 0, "PASS"
    yield "emails: the same contact is a finding without the variable", scan(contact), base, 1, "pii.email"
    yield "emails: another address stays a finding", scan(f("both.txt", f"{s.public_email} {s.email}\n")), environment(s, PRIVACY_PUBLIC_EMAILS=s.public_email), 1, "pii.email"
    yield "emails: a domain instead of a whole address is refused", scan(contact), environment(s, PRIVACY_PUBLIC_EMAILS=s.email.split("@")[1]), 2, "whole addresses"
    yield "emails: the variable cannot allow a denylisted name", scan(f("p.txt", f"{s.account}@{s.email.split('@')[1]}\n")), environment(s, PRIVACY_PUBLIC_EMAILS=f"{s.account}@{s.email.split('@')[1]}"), 1, "identity.denylist"


def run_cases(s: Synthetic) -> int:
    failures = 0
    with tempfile.TemporaryDirectory(prefix="privacy-selftest-") as t:
        d = Path(t)
        total = 0
        for name, args, env, want, needle in cases(s, d):
            total += 1
            report = d / f"report-{total}.json"
            if args[0] == "scan" and "--json" not in args and want != 2:
                args = [*args, "--json", str(report)]
            q = gate(args, env)
            out = q.stdout + q.stderr + (report.read_text() if report.exists() else "")
            leaked = s.leaks(out)
            ok = q.returncode == want and needle in out and not leaked
            failures += not ok
            print(f"{'ok  ' if ok else 'FAIL'} {name}: exit {q.returncode} (expected {want}), synthetic values in the output: {leaked}")
            if not leaked:
                print("".join(f"       | {ln}\n" for ln in (q.stdout + q.stderr).splitlines()[:6]), end="")
        # the tools the gate starts must not inherit the list: a stand-in archive tool dumps its environment
        tools = d / "tools"
        tools.mkdir()
        dump = d / "tool-env.txt"
        for tool in ("7zz", "7z", "msiextract"):
            (tools / tool).write_text(f"#!/bin/sh\n/usr/bin/env >> '{dump}'\n/usr/bin/env >&2\nexit 1\n")
            (tools / tool).chmod(0o755)
        exe = d / "setup.exe"
        exe.write_bytes(b"MZ\x00\x00" + os.urandom(64))
        q = gate(["scan", str(exe), "--require-open"], environment(s, PATH=f"{tools}:{os.environ.get('PATH', '/usr/bin:/bin')}"))
        seen = dump.read_text() if dump.exists() else ""
        leaked = s.leaks(q.stdout + q.stderr + seen)
        ok = q.returncode == 1 and bool(seen) and "PRIVACY_DENYLIST" not in seen and not leaked
        failures += not ok
        print(f"{'ok  ' if ok else 'FAIL'} env dump by a tool the gate starts: it ran ({bool(seen)}), saw PRIVACY_DENYLIST: {'PRIVACY_DENYLIST' in seen}, synthetic values: {leaked}")
        # xtrace: the publication step's command, run by a shell that traces every expansion
        hit = d / "hit.txt"
        hit.write_text(f"{s.account} {s.first} {s.last} {s.host} {s.email}\n")
        q = subprocess.run(["bash", "-euxo", "pipefail", "-c", 'python3 -I "$1" scan --require-denylist "$2"', "gate", str(GATE), str(hit)],
                           capture_output=True, text=True, env=environment(s), timeout=600)
        traced = "+ python3" in q.stderr
        leaked = s.leaks(q.stdout + q.stderr)
        ok = q.returncode == 1 and traced and not leaked
        failures += not ok
        print(f"{'ok  ' if ok else 'FAIL'} shell xtrace around the gate: traced ({traced}), exit {q.returncode}, synthetic values: {leaked}")
        total += 2
    print(f"privacy self-test: {total} cases, {failures} failed")
    return 1 if failures else 0


def demo_hit(s: Synthetic) -> int:
    """The publication gate over a synthetic leak. Its exit status is returned as it is, so the job fails."""
    with tempfile.TemporaryDirectory(prefix="privacy-demo-") as t:
        d = Path(t) / "to-publish"
        d.mkdir()
        (d / "EVIDENCE-demo.txt").write_text(f"ledger: /Users/{s.account}/ledger\nsigned on {s.host} by {s.first} {s.last} <{s.email}>\n")
        (d / f"{s.account}-notes.txt").write_text("nothing here\n")
        (d / "bundle.zip").write_bytes(zip_of({f"{s.first}.{s.last}/{s.host}.log": f"{s.account}\n".encode()}))
        broken = zip_of({f"{s.account}.txt": b"x" * 400})
        (d / "broken.zip").write_bytes(broken[:120])
        sys.stdout.flush()
        q = subprocess.run(["bash", "-euxo", "pipefail", "-c", 'python3 -I "$1" scan --require-denylist --require-open "$2"', "gate", str(GATE), str(d)],
                           env=environment(s), capture_output=True, text=True, timeout=600)
        out = q.stdout + q.stderr
        leaked = s.leaks(out)
        if leaked:
            print(f"LEAK: {leaked} synthetic values in the gate's output (not printed)")
            return 3
        print(out, end="")
        print(f"demonstration: the gate exited {q.returncode} on the synthetic hit; synthetic values in its output: 0")
        return q.returncode


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("cmd", choices=("run", "demo-hit", "check-log"))
    ap.add_argument("--seed", required=True)
    ap.add_argument("log", nargs="?", type=Path)
    a = ap.parse_args(argv)
    s = Synthetic(a.seed)
    if a.cmd == "run":
        return run_cases(s)
    if a.cmd == "demo-hit":
        return demo_hit(s)
    text = a.log.read_text(errors="replace")
    plain = privacy_scan.normalized(text)
    found = sum(f in plain for f in s.forbidden())
    print(f"{a.log.name}: {len(text.splitlines())} lines, {len(s.forbidden())} synthetic values searched, {found} present")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
# demonstration branch only (never merged): this comment makes the self-test workflow run
