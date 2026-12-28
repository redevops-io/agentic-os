"""The publication privacy gate (scripts/release/privacy_scan.py), the source redaction in the signing scripts, and the places that run them.

Every name here is made up. Tokens and key blocks are assembled at run time, so no secret-shaped text is stored in this file.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import lzma
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import zipfile
import zlib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "release"))
import privacy_scan as ps  # noqa: E402
import verify_signed as vs  # noqa: E402

SIGN = ROOT / "packaging" / "signing"
USER = "synthuser"                       # a made-up operator account
DIGITS = "a1B2c3D4e5F6g7H8i9J0" * 4


def scanner(**kw):
    """A scanner as CI sees the world: a generic account, nothing from this machine's environment."""
    args = dict(denylist=[], license_file=ROOT / "LICENSE.md", require_open=False, env={}, account="runner", home="/home/runner")
    args.update(kw)
    return ps.build_scanner(**args)


def scan(tmp_path, data: bytes | str, name: str = "EVIDENCE-test.txt", **kw):
    p = tmp_path / name
    p.write_bytes(data.encode() if isinstance(data, str) else data)
    s = scanner(**kw)
    s.scan_file(p, name)
    return s


def rules(s) -> dict[str, int]:
    out: dict[str, int] = {}
    for (rule, _, _), n in s.findings.items():
        out[rule] = out.get(rule, 0) + n
    return out


# ------------------------------------------------------------------------------------------------ the negative control: unredacted signing evidence
def leaked_evidence(home: str, owner: str) -> str:
    """Synthetic macOS signing evidence as the tools print it before redaction: 9 home paths and 11 `ls -l` owner columns, among the
    values that are legitimate evidence and must stay."""
    work = f"{home}/qualification/signing/out-macos"
    ls = "".join(f"{mode} {links} {owner}  staff  -    {size} Nov 29 15:57 {what}\n" for mode, links, size, what in (
        ("drwxr-xr-x@", 5, 238, "."), ("drwx------ ", 6, 192, ".."), ("-rw-r--r--@", 1, 113632, ".VolumeIcon.icns"),
        ("drwxr-xr-x ", 3, 102, "Example.app"), ("lrwxr-xr-x ", 1, 13, "Applications -> /Applications")))
    ls2 = "".join(f"{mode} {links} {owner}  staff  -    {size} Nov 29 16:31 {what}\n" for mode, links, size, what in (
        ("drwx------@", 6, 272, "."), ("drwx------ ", 4, 128, ".."), ("-rw-r--r--@", 1, 113632, ".VolumeIcon.icns"),
        ("drwx------+", 5, 170, ".fseventsd"), ("drwxr-xr-x ", 3, 102, "Example.app"), ("lrwx------ ", 1, 13, "Applications -> /Applications")))
    return (
        "Example App 0.0.0 (macOS arm64) -- signing evidence\n"
        "host:       macOS 15.0 (24A000) arm64; CLT: 16.0.0.0.1\n"
        "tool codesign: /usr/bin/codesign\n"
        "MODE: REAL signing; notarize + staple with a keychain profile; the profile name is not recorded\n"
        f"ledger: {home}/signing-ledger (scope used once; --allow-reuse=0)\n"
        f"--- ls -la of the input dmg root\ntotal 232\n{ls}"
        + "".join(f"Executable={work}/work/stage/Example.app/Contents/MacOS/{b}\n" for b in ("sidecar", "launcher", "bundle"))
        + "Authority=Developer ID Application: ReDevOps.io LLC (Q8A92DM4T7)\nTeamIdentifier=Q8A92DM4T7\n"
        f"Executable={work}/Example.dmg\n"
        "NOTARY: submission id=00000000-1111-2222-3333-444444444444 status=Accepted (log: notary/log.json, sha256=" + "ab" * 32 + ")\n"
        f"Processing: {work}/Example.dmg\nThe validate action worked!\n"
        f"--- output dmg root listing\ntotal 232\n{ls2}"
        f"stapler validate on the app copied out of the dmg: exit=65: Processing: {work}/verify/app/Example.app\n"
        f"spctl [dmg] exit=0: {work}/Example.dmg: accepted source=Notarized Developer ID\n"
        f"spctl [app copy] exit=0: {work}/verify/app/Example.app: accepted\n"
    )


def test_negative_control_unredacted_evidence_is_refused_without_knowing_the_name(tmp_path, capsys):
    s = scan(tmp_path, leaked_evidence(f"/Users/{USER}", USER))
    assert rules(s) == {"home-path.macos": 9, "identity.ls-owner": 11}
    assert ps.print_report(s) == 1
    printed = capsys.readouterr().out + json.dumps(s.report())
    assert USER not in printed and "REFUSED" in printed and "home-path.macos  EVIDENCE-test.txt:5" in printed


def test_the_operator_run_also_counts_every_occurrence_of_the_account(tmp_path):
    s = scan(tmp_path, leaked_evidence(f"/Users/{USER}", USER), account=USER, home=f"/Users/{USER}")
    assert rules(s)["identity.running-account"] == 20 and rules(s)["identity.home-directory"] == 9


def test_the_redacted_form_passes_and_keeps_the_legitimate_values(tmp_path):
    clean = leaked_evidence("<home>", "<user>")
    s = scan(tmp_path, "REDACTED (privacy): the home directory is <home>, the account <user>.\n" + clean)
    assert rules(s) == {} and ps.print_report(s) == 0
    for keep in ("Q8A92DM4T7", "ReDevOps.io LLC", "00000000-1111-2222-3333-444444444444", "ab" * 32):
        assert keep in clean


# ------------------------------------------------------------------------------------------------ redaction at the source
def shell_redact(text: str, home: str, account: str, assert_file: Path | None = None):
    script = f'die() {{ echo "ERROR: $*" >&2; exit 1; }}; . "{SIGN}/signing-common.sh"; r0p_account() {{ printf "%s\\n" "{account}"; }}; '
    script += f'r0p_privacy_assert "{assert_file}"' if assert_file else "r0p_privacy_redact"
    return subprocess.run(["/bin/bash", "-c", script], input=text, capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin", "HOME": home, "LC_ALL": "C"})


needs_perl = pytest.mark.skipif(not (Path("/usr/bin/perl").exists() and Path("/bin/bash").exists()), reason="needs /usr/bin/perl and bash")


@needs_perl
def test_source_redaction_produces_exactly_the_redacted_form(tmp_path):
    q = shell_redact(leaked_evidence(f"/Users/{USER}", USER), f"/Users/{USER}", USER)
    assert q.returncode == 0, q.stderr
    assert q.stdout == leaked_evidence("<home>", "<user>")                      # only the identity changed; every other byte is the same
    assert rules(scan(tmp_path, q.stdout, account=USER, home=f"/Users/{USER}")) == {}


@needs_perl
@pytest.mark.parametrize("line", [
    "path=/Users/otherperson/x", "path=/home/otherperson/x", r"path=C:\Users\otherperson\x", "path=C:/Users/otherperson/x",
    "-rw-r--r--  1 otherperson  staff  10 Jan  1 00:00 f", "tmp /private/tmp/t-501/-Users-otherperson-repo/x", f"signed by {USER} here",
])
def test_source_redaction_removes_other_shapes_too(tmp_path, line):
    q = shell_redact(line + "\n", f"/Users/{USER}", USER)
    assert q.returncode == 0 and "otherperson" not in q.stdout and USER not in q.stdout, q.stdout


@needs_perl
def test_source_redaction_leaves_runner_paths_and_ordinary_text_alone():
    text = ("/Users/runner/work/a /home/runner/b C:\\Users\\runneradmin\\c /usr/bin/codesign\n"
            "-rw-r--r--  1 root  wheel  10 Jan  1 00:00 f\nsha256=" + "0f" * 32 + "\n")
    assert shell_redact(text, "/Users/runner", "runner").stdout == text


@needs_perl
def test_an_evidence_file_that_still_holds_an_identity_stops_the_signing_script(tmp_path):
    f = tmp_path / "EVIDENCE.txt"
    f.write_text(f"ledger: /Users/{USER}/ledger\n")
    q = shell_redact("", f"/Users/{USER}", USER, assert_file=f)
    assert q.returncode != 0 and "must not be published" in q.stderr and USER not in q.stderr
    f.write_text("ledger: <home>/ledger\n")
    assert shell_redact("", f"/Users/{USER}", USER, assert_file=f).returncode == 0
    f.write_text("")
    assert shell_redact("", f"/Users/{USER}", USER, assert_file=f).returncode != 0


def test_every_write_into_the_signing_evidence_is_redacted():
    mac = (SIGN / "sign_and_notarize_r0prime_macos_v3.sh").read_text()
    writes = [ln for ln in mac.splitlines() if re.search(r'>>\s*"\$EVIDENCE"', ln)]
    assert len(writes) == 3 and all("r0p_privacy_redact" in ln for ln in writes), writes
    assert mac.index('r0p_privacy_assert "$EVIDENCE"') < mac.index("\nFINISHED=1\n")
    win = (SIGN / "sign_windows_r0prime_v3.sh").read_text()
    assert '} 2>&1 | scrub | r0p_privacy_redact > "$EVID_TMP"' in win
    assert win.index('r0p_privacy_assert "$EVID_TMP"') < win.index('mv "$EVID_TMP" "$OUTDIR/EVIDENCE.txt"')
    assert not re.search(r'>>\s*"\$EVID_TMP"|>>\s*"\$OUTDIR/EVIDENCE\.txt"', win)


# ------------------------------------------------------------------------------------------------ home path shapes and the allowlist
@pytest.mark.parametrize("text,rule", [
    ("in /Users/jdoe/x", "home-path.macos"), ("file:///Users/jdoe/x", "home-path.macos"), ("in /home/jdoe/x", "home-path.linux"),
    ("HOME=/home/jdoe", "home-path.linux"), (r"C:\Users\jdoe\x", "home-path.windows"), ("D:/Users/jdoe/x", "home-path.windows"),
    (r'{"p": "C:\\Users\\jdoe\\x"}', "home-path.windows"), (r"HOMEPATH=\Users\jdoe", "home-path.windows"), ("/mnt/c/Users/jdoe/x", "home-path.macos"),
    ("/tmp/s/-Users-jdoe-repo/f", "home-path.slug"), ("file=%2FUsers%2Fjdoe%2Fx", "home-path.url-encoded"),
])
def test_home_paths_of_a_person_are_findings(tmp_path, text, rule):
    s = scan(tmp_path, text + "\n")
    assert rule in rules(s), rules(s)
    assert "jdoe" not in json.dumps(s.report())


@pytest.mark.parametrize("text", [
    "/Users/runner/work/repo", "/home/runner/work", r"C:\Users\runneradmin\AppData", r"C:\Users\RUNNER~1\AppData", "C:/Users/Public/x", "/Users/Shared/x",
    r"C:\Users\Default User\x", "/home/linuxbrew/.linuxbrew/bin", "/Users/<user>/x", "<home>/x", "/home/$USER/x", r"C:\Users\%USERNAME%\x", "/Users/.../x",
    "https://example.com/home/page", "see docs/home/index.html",
])
def test_ci_runner_homes_and_placeholders_are_allowed(tmp_path, text):
    assert rules(scan(tmp_path, text + "\n")) == {}


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le"])
def test_utf16_text_is_read(tmp_path, encoding):
    s = scan(tmp_path, "root is C:\\Users\\jdoe\\AppData\r\n".encode(encoding))
    assert "home-path.windows" in rules(s)


def test_utf16le_inside_an_installer_is_read_for_identities(tmp_path):
    binary = b"\x00\x01\x02" * 50 + f"C:\\Users\\{USER}\\build".encode("utf-16-le") + b"\x00" * 20
    s = scanner(account=USER, home="/home/runner")
    s.member(binary, "App.exe!inner.dll", "inner.dll", "installer", 1)
    assert "identity.running-account" in rules(s)


# ------------------------------------------------------------------------------------------------ secrets, network and personal data
SECRETS = {
    "secret.github-token": ["gh" + "p_" + DIGITS[:36], "gh" + "s_" + DIGITS[:36], "github_" + "pat_" + DIGITS[:70]],
    "secret.aws-access-key": ["AK" + "IA" + "Z9Y8X7W6V5U4T3S2"],
    "secret.aws-secret-key": ["aws_secret_" + "access_key = " + DIGITS[:40]],
    "secret.cloudflare-token": ["cf" + "ut_" + DIGITS[:44], "CLOUDFLARE_" + "API_TOKEN=" + DIGITS[:40], "X-Auth-" + "Key: " + "0a1b2" * 7 + "cd"],
    "secret.api-key": ["sk-" + "ant-" + DIGITS[:48], "AI" + "za" + DIGITS[:35]],
    "secret.private-key": ["-----BEGIN " + "OPENSSH PRIVATE KEY-----", "-----BEGIN " + "PRIVATE KEY-----"],
    "secret.jwt": ["ey" + "J" + DIGITS[:20] + ".ey" + "J" + DIGITS[:20] + "." + DIGITS[:20]],
    "secret.bearer-token": ["Authorization: Bear" + "er " + DIGITS[:32]],
    "secret.basic-auth": ["Authorization: Ba" + "sic " + "dXNlcjpwYXNzd29yZDE="],
    "secret.password-in-url": ["postgres://svc:" + "Sup3rS3cret" + "@db.example.com/x"],
}


@pytest.mark.parametrize("rule,sample", [(r, s) for r, samples in SECRETS.items() for s in samples])
def test_credentials_are_findings_and_are_never_printed(tmp_path, capsys, rule, sample):
    s = scan(tmp_path, f"value: {sample}\n")
    assert rule in rules(s), rules(s)
    ps.print_report(s)
    secret_part = sample.split()[-1] if "PRIVATE KEY" not in sample else "PRIVATE KEY"
    assert secret_part not in capsys.readouterr().out.replace("secret.private-key", "")


def test_documented_example_keys_are_not_findings(tmp_path):
    assert rules(scan(tmp_path, "AK" + "IAIOSFODNN7EXAMPLE\nSHA256SUMS -----BEGIN SSH SIGNATURE-----\n")) == {}


@pytest.mark.parametrize("text,rule", [
    ("db at 10.1.2.3", "net.private-ip"), ("gw 192.168.1.1.", "net.private-ip"), ("172.20.0.5:5432", "net.private-ip"), ("tailnet 100.101.102.103", "net.private-ip"),
    ("v6 fd12:3456:789a::1", "net.private-ipv6"), ("ssh build-box.local", "net.internal-host"), ("http://git.corp.lan/x", "net.internal-host"),
    ("node-a.tail1234.ts.net", "net.internal-host"), ("on Somebodys-MacBook-Pro", "pii.device-name"), ("Serial Number (system): C02XY12345", "pii.device-serial"),
    ("notarytool submit --keychain-profile my-notary x.dmg", "pii.keychain-profile"), ("write to jane.doe@mailhost-synthetic.net", "pii.email"),
])
def test_private_addresses_hosts_and_personal_data_are_findings(tmp_path, text, rule):
    assert rule in rules(scan(tmp_path, text + "\n"))


@pytest.mark.parametrize("text", [
    "bind 127.0.0.1 and 0.0.0.0; public 8.8.8.8", "build 10.0.19041.1 and version 10.1.2.3.4", "settings.local.json .env.local /usr/local/bin",
    "http://host.docker.internal:8000", '"path": "usr/share/doc/adduser/examples/adduser.local",', "person@example.com a@b.test", "Co-Authored-By: x <noreply@anthropic.com>", "123+someone@users.noreply.github.com",
    "git@github.com:org/repo.git", "icon@2x.png", "pkg:npm/react@18.3.1", "--keychain-profile <profile>", "TeamIdentifier=Q8A92DM4T7 id=599aee3f-8b56-48a9-8e54-9ea49eff5ce2",
])
def test_ordinary_evidence_text_is_not_a_finding(tmp_path, text):
    assert rules(scan(tmp_path, text + "\n")) == {}


def test_the_adduser_allowance_is_that_one_name_only(tmp_path):
    assert rules(scan(tmp_path, "usr/share/doc/adduser/examples/adduser.local\n")) == {}
    for text in ("ping build-adduser.local", "x.adduser.local", "nas.local", "adduser.lan", "adduser.internal"):
        assert "net.internal-host" in rules(scan(tmp_path, text + "\n")), text


def test_public_contacts_come_from_outside_the_repository_as_whole_addresses(tmp_path):
    text = "contact team@project-synthetic.org or other@project-synthetic.org\n"
    assert rules(scan(tmp_path, text)) == {"pii.email": 2}
    assert rules(scan(tmp_path, text, env={"PRIVACY_PUBLIC_EMAILS": "team@project-synthetic.org"})) == {"pii.email": 1}
    with pytest.raises(ps.ConfigError):
        scanner(env={"PRIVACY_PUBLIC_EMAILS": "project-synthetic.org"})


def test_every_rule_has_an_anchor_and_a_match_far_into_a_large_file_is_found(tmp_path):
    every = set(ps.GENERIC_RULES) | set(ps.SECRET_RULES) | set(ps.EVIDENCE_SECRET_RULES) | {"secret.private-key"}
    assert every == set(ps.ANCHORS) and all(a == a.lower() for anchors in ps.ANCHORS.values() for a in anchors)
    filler = b"ordinary line of evidence\n" * 40000
    for at in (0, 5000, 8191, 8192, 16383, 16384, 24577, len(filler)):
        cut = filler.rfind(b"\n", 0, at) + 1 if at < len(filler) else at
        # anchors close together, then the thing itself: the windows must still cover it
        data = filler[:cut] + (b"see /Users/runner/a\n" * 900) + b"see /Users/jdoe/x\n" + filler[cut:]
        s = scan(tmp_path, data)
        assert rules(s) == {"home-path.macos": 1}, at
        assert [line for _, _, line in s.findings] == [data[:data.index(b"/Users/jdoe")].count(b"\n") + 1]


# ------------------------------------------------------------------------------------------------ run-time identities
def test_the_running_account_and_the_private_denylist_are_added_at_run_time(tmp_path):
    deny = tmp_path / "deny.txt"
    deny.write_text("# private\nZebraCodename\n")
    text = f"built by {USER} for zebracodename; quartzalias too\n"
    assert rules(scan(tmp_path, text)) == {}
    s = scan(tmp_path, text, account=USER, env={"PRIVACY_DENYLIST_FILE": str(deny), "PRIVACY_DENYLIST": "quartzalias\n"})
    assert rules(s) == {"identity.running-account": 1, "identity.denylist": 2}
    assert not any(w in json.dumps(s.report()).lower() for w in (USER, "zebra", "quartz"))
    assert rules(scan(tmp_path, "the runner ran\n", account="runner")) == {}                # a generic CI account names nobody


def test_a_denylist_that_cannot_be_read_or_is_unusable_stops_the_check(tmp_path):
    with pytest.raises(ps.ConfigError):
        scanner(env={"PRIVACY_DENYLIST_FILE": str(tmp_path / "missing")})
    with pytest.raises(ps.ConfigError):
        scanner(env={"PRIVACY_DENYLIST": "ab"})
    f = tmp_path / "x.txt"
    f.write_text("clean\n")
    q = subprocess.run([sys.executable, "-I", str(ROOT / "scripts/release/privacy_scan.py"), "scan", str(f), "--denylist", str(tmp_path / "missing")],
                       capture_output=True, text=True)
    assert q.returncode == 2


def test_a_member_or_file_called_after_a_person_is_found_and_not_printed(tmp_path):
    z = io.BytesIO()
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr(f"Users/{USER}/notes.txt", "nothing\n")
    s = scan(tmp_path, z.getvalue(), "bundle.zip", account=USER)
    assert "identity.running-account" in rules(s) and USER not in json.dumps(s.report())


# ------------------------------------------------------------------------------------------------ archives
def tar_bytes(members: dict[str, bytes], uname: str = "root", mode: str = "w") -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode=mode) as t:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size, info.uname, info.gname = len(data), uname, "root"
            t.addfile(info, io.BytesIO(data))
    return out.getvalue()


def zip_bytes(members: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return out.getvalue()


LEAK = b"log: /Users/jdoe/secret-work\n"


@pytest.mark.parametrize("name,data", [
    ("a.zip", zip_bytes({"d/log.txt": LEAK})),
    ("a.tar.gz", tar_bytes({"log.txt": LEAK}, mode="w:gz")),
    ("a.tar.xz", tar_bytes({"log.txt": LEAK}, mode="w:xz")),
    ("a.tar.bz2", tar_bytes({"log.txt": LEAK}, mode="w:bz2")),
    ("log.txt.gz", gzip.compress(LEAK)),
    ("log.txt.xz", lzma.compress(LEAK)),
    ("nested.zip", zip_bytes({"inner.tar.gz": tar_bytes({"deep.zip": zip_bytes({"log.txt": LEAK})}, mode="w:gz")})),
])
def test_text_inside_archives_is_read(tmp_path, name, data):
    assert "home-path.macos" in rules(scan(tmp_path, data, name))


def test_the_owner_of_a_tar_member_is_an_account_name(tmp_path):
    assert rules(scan(tmp_path, tar_bytes({"f": b"x\n"}, uname="jdoe"), "a.tar")) == {"identity.archive-owner": 1}
    assert rules(scan(tmp_path, tar_bytes({"f": b"x\n"}, uname="runner"), "b.tar")) == {}


# ------------------------------------------------------------------------------------------------ fail closed
def encrypted_zip() -> bytes:
    b = bytearray(zip_bytes({"f.txt": b"clean\n"}))
    b[6] |= 1                                                   # local header: the "encrypted" flag
    b[b.index(b"PK\x01\x02") + 8] |= 1                          # central directory: the same
    return bytes(b)


def deep(n: int) -> bytes:
    data = b"clean\n"
    for _ in range(n):
        data = zip_bytes({"d.zip": data})
    return data


@pytest.mark.parametrize("name,data,why", [
    ("blob.bin", b"\x00\x01\x02\x03binary", "unscannable.unknown-binary"),
    ("shot.png", b"\x89PNG\r\n\x1a\n\x00\x00", "unscannable.unknown-binary"),
    ("a.zip", zip_bytes({"f.txt": b"clean\n" * 100})[:60], "unscannable.corrupt-or-unsupported"),
    ("a.gz", gzip.compress(b"clean\n" * 100)[:30], "unscannable.corrupt-or-unsupported"),
    ("a.zip", b"this is not a zip\n", "unscannable.corrupt-or-unsupported"),
    ("a.7z", b"7z\xbc\xaf\x27\x1c\x00\x04", "unscannable.corrupt-or-unsupported"),
    ("e.zip", encrypted_zip(), "unscannable.encrypted-zip-member"),
    ("deep.zip", deep(12), "unscannable.nested-too-deep"),
    ("outer.zip", zip_bytes({"member.bin": b"\x00\xff\x00\xfe"}), "unscannable.unknown-binary"),
])
def test_evidence_that_cannot_be_scanned_is_a_failure(tmp_path, name, data, why):
    s = scan(tmp_path, data, name)
    assert any(r.startswith(why) for r in rules(s)), rules(s)
    assert ps.print_report(s) == 1


def test_missing_unreadable_linked_and_empty_inputs_fail(tmp_path):
    clean = tmp_path / "clean.txt"
    clean.write_text("clean\n")
    link = tmp_path / "link.txt"
    link.symlink_to(clean)
    for p in (tmp_path / "nothing-here", link):
        s = scanner()
        s.scan_path(p)
        assert "unscannable.not-a-regular-file" in rules(s)
    empty = tmp_path / "empty"
    empty.mkdir()
    s = scanner()
    s.scan_path(empty)
    assert ps.print_report(s) == 1
    assert ps.print_report(scanner()) == 1                                          # scanning nothing is not a pass
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        locked = tmp_path / "locked.txt"
        locked.write_text("x\n")
        locked.chmod(0)
        s = scanner()
        s.scan_path(locked)
        locked.chmod(0o600)
        assert any(r.startswith("unscannable.unreadable") for r in rules(s))


# ------------------------------------------------------------------------------------------------ installers
def deb(members: dict[str, bytes], uname: str = "root") -> bytes:
    def ar_member(name: str, data: bytes) -> bytes:
        return f"{name:<16}{0:<12}{0:<6}{0:<6}{100644:<8}{len(data):<10}`\n".encode() + data + (b"\n" if len(data) % 2 else b"")
    return b"!<arch>\n" + ar_member("debian-binary", b"2.0\n") + ar_member("data.tar.gz", tar_bytes(members, uname, "w:gz"))


def key_file() -> bytes:
    return ("-----BEGIN " + "RSA PRIVATE KEY-----\n" + "QUJD" * 16 + "\n-----END " + "RSA PRIVATE KEY-----\n").encode()


def test_installers_keep_identity_and_secret_rules_only(tmp_path):
    third_party = b"built in /home/upstreamdev/crate by maintainer@upstream-synthetic.net; try 192.168.0.1\n"
    assert rules(scan(tmp_path, deb({"usr/share/doc/NOTES": third_party}), "App_1_amd64.deb", account=USER)) == {}
    assert "identity.running-account" in rules(scan(tmp_path, deb({"usr/lib/f": f"/Users/{USER}/x".encode()}), "App_2.deb", account=USER))
    token = ("gh" + "p_" + DIGITS[:36]).encode()
    assert "secret.github-token" in rules(scan(tmp_path, deb({"usr/lib/f": token}), "App_3.deb"))


def test_the_installer_key_rule_applies_to_key_files_not_to_keys_inside_binaries(tmp_path):
    library = b"\x7fELF\x00\x00" + key_file() + b"\x00self-test\x00"                  # the libgnutls shape
    assert rules(scan(tmp_path, deb({"usr/lib/libgnutls.so.30": library}), "App_4.deb")) == {}
    assert "secret.private-key" in rules(scan(tmp_path, deb({"usr/share/app/id_rsa": key_file()}), "App_5.deb"))
    assert "secret.private-key" in rules(scan(tmp_path, library, "evidence.bin"))     # evidence gets no such allowance


def pyinstaller(members: dict[str, bytes]) -> bytes:
    body, toc = b"", b""
    for name, data in members.items():
        packed = zlib.compress(data)
        raw = name.encode() + b"\0"
        toc += struct.pack("!IIIIBc", 18 + len(raw), len(body), len(packed), len(data), 1, b"x") + raw
        body += packed
    total = len(body) + len(toc) + 88
    cookie = b"MEI\x0c\x0b\n\x0b\x0e" + struct.pack("!IIII", total, len(body), len(toc), 312) + b"python".ljust(64, b"\0")
    return b"\x7fELF" + b"\0" * 60 + body + toc + cookie


def test_the_compressed_entries_of_a_pyinstaller_sidecar_are_read(tmp_path):
    exe = pyinstaller({"data/build.txt": f"/Users/{USER}/work\n".encode()})
    assert f"/Users/{USER}".encode() not in exe
    s = scan(tmp_path, deb({"usr/bin/sidecar": exe}), "App_6.deb", account=USER)
    assert "identity.running-account" in rules(s)


def test_an_installer_that_cannot_be_opened_is_reported_and_refused_when_required(tmp_path):
    s = scan(tmp_path, b"\x00not really a disk image" * 20, "App.dmg")
    assert s.not_opened and rules(s) == {}
    s = scan(tmp_path, b"\x00not really a disk image" * 20, "App.dmg", require_open=True)
    assert "unscannable.installer-not-opened" in rules(s)


REFUSED = "ERROR: Dangerous link path was ignored : Example/Applications : /Applications\n"


def test_an_extraction_counts_only_when_nothing_but_links_was_left_out():
    """7-Zip 23.01 (the CI runner) exits 2 on every disk image because of its /Applications shortcut; anything more is not an opened file."""
    assert ps.refused_links(0, "Everything is Ok\n") == []
    assert ps.refused_links(2, REFUSED + "Sub items Errors: 1\nArchives with Errors: 1\n") == ["Example/Applications : /Applications"]
    for rc, out in ((2, REFUSED + "Sub items Errors: 2\n"), (2, REFUSED + "ERROR: CRC Failed : a/b\nSub items Errors: 2\n"),
                    (2, REFUSED + "ERROR: Data Error : a/b\nSub items Errors: 1\n"), (2, "ERROR: Unsupported Method : x\nSub items Errors: 1\n"),
                    (2, REFUSED), (2, ""), (1, REFUSED + "Sub items Errors: 1\n"), (7, ""), (-9, "")):
        assert ps.refused_links(rc, out) is None, (rc, out)


# ------------------------------------------------------------------------------------------------ the one licence allowance
def test_the_pinned_licence_paragraph_is_the_one_in_license_md():
    passage = ps.license_passage(ROOT / "LICENSE.md")
    assert passage and passage.startswith(b"All authoring commits"), "LICENSE.md's authorship paragraph changed: review LICENSE_PASSAGE_SHA256"


def test_the_licence_allowance_is_the_passage_and_nothing_else(tmp_path):
    """The private term here is a phrase of that paragraph, so the test needs no name."""
    licence = (ROOT / "LICENSE.md").read_bytes()
    term = {"PRIVACY_DENYLIST": "authoring commits"}
    assert licence.count(b"authoring commits") == 1
    passage = ps.license_passage(ROOT / "LICENSE.md")
    for copy in (licence, licence.replace(b"\n", b"\r\n"), b"NOTICES\n\n" + licence):
        assert rules(scan(tmp_path, deb({"usr/share/doc/app/LICENSE.md": copy}), "App.deb", env=term)) == {}
    assert rules(scan(tmp_path, licence, "THIRD_PARTY_NOTICES.txt", env=term)).get("identity.denylist") is None       # a notices file
    elsewhere = deb({"usr/share/doc/app/LICENSE.md": licence + b"\nauthoring commits\n"})
    s = scan(tmp_path, elsewhere, "App.deb", env=term)                                                              # the same words elsewhere
    assert set(rules(s)) == {"identity.denylist"} and all(re.fullmatch(r"sha256:[0-9a-f]{16}!<denylist location [0-9a-f]{32}>", where) and not line
                                                          for _, where, line in s.findings)   # a term's member and line are never named
    assert not any("LICENSE" in where for _, where, _ in s.findings)
    altered = licence.replace(passage, passage.replace(b"identities", b"accounts"))
    assert altered != licence
    assert "identity.denylist" in rules(scan(tmp_path, deb({"usr/share/doc/app/LICENSE.md": altered}), "App.deb", env=term))
    assert "identity.denylist" in rules(scan(tmp_path, passage, "EVIDENCE.txt", env=term))                           # evidence gets none


def test_either_pinned_wording_is_allowed_from_either_checkout_and_only_as_a_whole_paragraph(tmp_path, monkeypatch):
    """A synthetic second wording stands for the other line's paragraph, which this checkout's LICENSE.md does not contain."""
    other = b"All authoring commits in this repository were made by Synthetic Author Zq,\nunder one identity."
    monkeypatch.setattr(ps, "LICENSE_PASSAGE_SHA256", (*ps.LICENSE_PASSAGE_SHA256, hashlib.sha256(other).hexdigest()))
    term = {"PRIVACY_DENYLIST": "Synthetic Author Zq"}
    inside = deb({"usr/share/doc/app/LICENSE.md": b"# L\n\n" + other + b"\n\nmore\n"})
    assert rules(scan(tmp_path, inside, "App.deb", env=term)) == {}
    for text in (b"# L\n" + other + b"\n\nmore\n",                       # not a paragraph of its own
                 b"# L\n\n" + other + b" And Synthetic Author Zq.\n\n",    # a longer paragraph
                 b"# L\n\n" + other + b"\n\nSynthetic Author Zq\n"):        # the name again elsewhere
        assert "identity.denylist" in rules(scan(tmp_path, deb({"usr/share/doc/app/LICENSE.md": text}), "App.deb", env=term)), text
    assert "identity.denylist" in rules(scan(tmp_path, inside, "App.deb", env=term, license_file=tmp_path / "no-such-licence"))
    assert "identity.denylist" in rules(scan(tmp_path, b"\n" + other + b"\n", "EVIDENCE.txt", env=term))


def test_a_plain_file_named_like_an_archive_is_read_inside_installers_and_refused_as_evidence(tmp_path):
    named = {"var/lib/dpkg/alternatives/builtins.7.gz": b"auto\n/usr/share/man/man7/builtins.7.gz\n"}
    assert rules(scan(tmp_path, deb(named), "App.deb", require_open=True)) == {}
    token = ("gh" + "p_" + DIGITS[:36]).encode()
    assert "secret.github-token" in rules(scan(tmp_path, deb({"x/notes.gz": token}), "App.deb", require_open=True))     # still read
    s = scan(tmp_path, deb({"x/real.7z": b"7z\xbc\xaf\x27\x1c\x00\x04"}), "App.deb", require_open=True)
    assert "unscannable.installer-not-opened" in rules(s)                                                           # a real archive we cannot open
    assert any(r.startswith("unscannable.") for r in rules(scan(tmp_path, b"auto\n", "builtins.7.gz")))


# ------------------------------------------------------------------------------------------------ staging and the places that publish
def test_staging_copies_nothing_when_any_file_has_a_finding(tmp_path):
    good, bad = tmp_path / "SHA256SUMS", tmp_path / "EVIDENCE.txt"
    good.write_text("0" * 64 + "  a file.dmg\n")
    bad.write_bytes(LEAK)
    tool = [sys.executable, "-I", str(ROOT / "scripts/release/privacy_scan.py"), "stage", "--into"]
    q = subprocess.run([*tool, str(tmp_path / "upload"), str(good), f"EVIDENCE-macos.txt={bad}"], capture_output=True, text=True)
    assert q.returncode == 1 and "nothing was staged" in q.stdout and "jdoe" not in q.stdout + q.stderr
    assert not (tmp_path / "upload").exists()
    bad.write_text("ledger: <home>/ledger\n")
    named = tmp_path / "Example App_1.0.dmg.sha256"
    named.write_text("0" * 64 + "\n")
    q = subprocess.run([*tool, str(tmp_path / "upload"), str(good), f"EVIDENCE-macos.txt={bad}", str(named)], capture_output=True, text=True)
    assert q.returncode == 0, q.stdout + q.stderr
    assert sorted(p.name for p in (tmp_path / "upload").iterdir()) == ["EVIDENCE-macos.txt", "Example.App_1.0.dmg.sha256", "SHA256SUMS"]


def test_the_release_manifest_step_refuses_a_set_with_a_finding(tmp_path):
    f = tmp_path / "EVIDENCE.txt"
    f.write_bytes(LEAK)
    with pytest.raises(vs.sp.Refused, match="privacy gate") as e:
        vs.privacy_gate([f])
    assert "jdoe" not in str(e.value)
    f.write_text("clean\n")
    vs.privacy_gate([f])
    source = (ROOT / "scripts/release/verify_signed.py").read_text()
    body = source.split("def release_manifest(")[1].split("\ndef main")[0]
    assert "privacy_gate([" in body and body.index("privacy_gate([") < body.index("return text")
    assert "scripts/release/privacy_scan.py" in vs.sp.PIN_FILES


def test_the_gate_uses_only_the_standard_library():
    text = (ROOT / "scripts/release/privacy_scan.py").read_text()
    found = {m.group(1).split(".")[0] for m in re.finditer(r"^\s*(?:from|import) ([A-Za-z_][\w.]*)", text, re.M)}
    assert found - {"__future__", "compression"} <= set(sys.stdlib_module_names), found


def workflow(name: str) -> dict:
    return yaml.safe_load((ROOT / ".github/workflows" / name).read_text())


def test_release_publish_scans_exactly_what_it_publishes_before_it_publishes():
    steps = workflow("release-publish.yml")["jobs"]["publish"]["steps"]
    runs = [str(s.get("run", "")) for s in steps]
    gate = next(i for i, r in enumerate(runs) if "privacy_scan.py scan" in r)
    create = next(i for i, r in enumerate(runs) if "gh release create" in r)
    assert gate < create and "--require-open" in runs[gate] and "||" not in runs[gate]
    assert not any(s.get("continue-on-error") or s.get("if") for s in (steps[gate], steps[create]))
    lines = runs[gate].splitlines()
    scan_line = next(line for line in lines if "privacy_scan.py scan" in line)
    hashed = set(re.findall(r"publish/\S+", next(line for line in lines if "scanned.sha256" in line)))
    published = set(re.findall(r"\s(publish/\S+?)(?:\s*\\)?$", runs[create], re.M))
    # one staged directory is checked, hashed for the after-publication proof, and uploaded whole, whether the run creates the release or adds groups to it.
    # What is scanned is that directory minus ONLY the files the step before printed as verified upstream source bytes (release_manifest.py
    # verbatim-sources: role source in the manifest AND Launchpad's / the pinned sha256); the two sets are disjoint and together are publish/*.
    assert published == hashed == {"publish/*"}
    assert '"${SCAN[@]}" release-notes.md' in scan_line and "publish/" not in scan_line
    assert 'for f in publish/*; do if ! grep -qxF -- "${f#publish/}" "$RUNNER_TEMP/verbatim.txt"; then SCAN+=("$f"); fi; done' in lines[lines.index(scan_line) - 1]
    assert lines[lines.index(scan_line) - 2].strip() == "SCAN=()"
    verbatim = next(i for i, r in enumerate(runs) if "release_manifest.py verbatim-sources" in r)
    assert verbatim == gate - 1 and '> "$RUNNER_TEMP/verbatim.txt"' in runs[verbatim] and "||" not in runs[verbatim]
    assert not steps[verbatim].get("continue-on-error") and not steps[verbatim].get("if") and "PRIVACY_DENYLIST" not in str(steps[verbatim].get("env"))
    assert "gh release upload" in runs[create] and "--clobber" not in runs[create]
    assert sum("gh release create" in r or "gh release upload" in r for r in runs) == 1


def test_every_job_that_requires_opened_installers_installs_what_opens_them():
    """Ubuntu's 7-Zip cannot read an AppImage's file system (it needs unsquashfs); msiextract and 7-Zip open the Windows installers
    and the disk image. None of that may depend on what a runner image happens to carry."""
    seen = 0
    for wf in sorted((ROOT / ".github/workflows").glob("*.yml")):
        for name, job in (yaml.safe_load(wf.read_text()).get("jobs") or {}).items():
            runs = "\n".join(str(s.get("run", "")) for s in job.get("steps") or [])
            if "privacy_scan.py scan --require-open" in runs:
                seen += 1
                assert re.search(r"apt-get install -y -qq 7zip msitools squashfs-tools$", runs, re.M), f"{wf.name}:{name}"
    assert seen >= 2


def test_the_published_release_acceptance_scans_every_live_asset_and_cannot_skip_it():
    job = workflow("published-artifacts-acceptance.yml")["jobs"]["privacy"]
    text = "\n".join(str(s.get("run", "")) for s in job["steps"])
    assert 'bash packaging/acceptance/gh_release_download.sh "$TAG" -R "$GITHUB_REPOSITORY" -D published/assets\n' in text      # no -p: the whole release; retried only on a GitHub 5xx
    assert "privacy_scan.py scan --require-open ${REQUIRE_DENYLIST} --json privacy_scan.json published" in text
    assert "||" not in text and not job.get("if") and not any(s.get("continue-on-error") for s in job["steps"])
    assert not re.search(r"gh release (?!download)|gh api[^\n]*(-X|--method|-f |-F )", text)          # read only


def jobs_naming_the_denylist():
    for wf in sorted((ROOT / ".github/workflows").glob("*.yml")):
        doc = yaml.safe_load(wf.read_text())
        for name, job in (doc.get("jobs") or {}).items():
            if "secrets.PRIVACY_DENYLIST" in yaml.safe_dump(job):
                yield wf.name, doc, name, job


def test_the_denylist_secret_reaches_only_the_step_that_scans_and_is_never_expanded_or_dumped():
    """GitHub's masking is not relied on: the value is one opaque line, it is given to one step's environment, no command refers to it, and
    no step that holds it traces its shell or prints its environment."""
    seen = []
    for wf, doc, name, job in jobs_naming_the_denylist():
        assert "secrets.PRIVACY_DENYLIST" not in yaml.safe_dump({"env": doc.get("env"), "job_env": job.get("env")}), f"{wf}: not for a whole job"
        for step in job["steps"]:
            run = str(step.get("run", ""))
            assert "secrets.PRIVACY_DENYLIST" not in run + yaml.safe_dump(step.get("with")), f"{wf}: never in a command or an action input"
            assert not re.search(r"\$\{?PRIVACY_DENYLIST", run), f"{wf}: no command refers to the variable"
            if "secrets.PRIVACY_DENYLIST" in yaml.safe_dump(step.get("env")):
                seen.append(wf)
                assert not re.search(r"set\s+-\w*x|bash\s+-\w*x|^\s*(env|printenv|export -p|set)\s*($|\|)", run, re.M), f"{wf}: no trace, no dump"
                assert "xtrace" not in str(step.get("shell", "")) and " -x" not in str(step.get("shell", ""))
                assert re.search(r"scripts/release/(privacy_scan\.py|publish\.py watch|image_gate\.py)", run), f"{wf}: the step that holds it scans"
    assert {"release-publish.yml", "publication-privacy-watch.yml", "published-artifacts-acceptance.yml"} <= set(seen)


def test_a_pull_request_never_gets_the_denylist():
    """A pull_request run executes the pull request's own scripts, and its log is public."""
    for wf, doc, name, job in jobs_naming_the_denylist():
        triggers = doc.get(True, doc.get("on", {})) or {}
        if "pull_request" in triggers or "pull_request_target" in triggers:
            for step in job["steps"]:
                value = (step.get("env") or {}).get("PRIVACY_DENYLIST")
                if value is not None:
                    assert value == "${{ github.event_name == 'workflow_dispatch' && secrets.PRIVACY_DENYLIST || '' }}", wf
    selftest = (ROOT / ".github/workflows/privacy-gate-selftest.yml").read_text()
    assert "secrets." not in selftest and "pull_request_target" not in selftest


def test_every_publishing_workflow_requires_the_denylist_before_it_publishes():
    publishes = {"release-publish.yml": "gh release create", "snap-railsapps.yml": 'snapcraft upload "snaps/$name"',
                 "snap-railsapps-metadata.yml": "snapcraft upload-metadata metadata-carrier.snap",
                 "oci-redevops-ts.yml": "compose.bundle.yml publish --app", "oci-desktop-release.yml": "oras push",
                 "native-packaging.yml": None}
    checked = set()
    for wf, command in publishes.items():
        if command is None or not (ROOT / ".github/workflows" / wf).is_file():
            continue
        for job in yaml.safe_load((ROOT / ".github/workflows" / wf).read_text())["jobs"].values():
            runs = [str(s.get("run", "")) for s in job["steps"]]
            publish = [i for i, r in enumerate(runs) if command in r]
            if not publish:
                continue
            gates = [i for i, r in enumerate(runs) if "privacy_scan.py scan" in r and "--require-denylist" in r]
            assert gates and gates[0] <= publish[0], wf
            gate = job["steps"][gates[0]]
            assert not gate.get("continue-on-error") and gate.get("if") == job["steps"][publish[0]].get("if") and "|| true" not in runs[gates[0]], wf
            assert gate["env"]["PRIVACY_DENYLIST"] == "${{ secrets.PRIVACY_DENYLIST }}", wf
            checked.add(wf)
    assert "oci-redevops-ts.yml" in checked, "the bundle publisher's publish step was not found, so its gate was not checked"
    assert "oci-desktop-release.yml" in checked, "the arm64 GHCR publisher's push step was not found, so its gate was not checked"


def test_release_publish_proves_that_what_became_public_is_what_was_scanned():
    steps = workflow("release-publish.yml")["jobs"]["publish"]["steps"]
    runs = [str(s.get("run", "")) for s in steps]
    gate = next(i for i, r in enumerate(runs) if "privacy_scan.py scan" in r)
    create = next(i for i, r in enumerate(runs) if "gh release create" in r)
    proof = next(i for i, r in enumerate(runs) if "release_manifest.py published-check" in r)          # the comparison itself: release_manifest.published_problems
    assert gate < create < proof and "scanned.sha256" in runs[gate] and "release-notes.md" in runs[gate] and "scanned.sha256" in runs[proof]
    assert "--notes-file release-notes.md" in runs[create] and '--notes "' not in runs[create]
    assert "THE PUBLIC RELEASE IS NOT WHAT WAS SCANNED" in (ROOT / "scripts" / "release" / "release_manifest.py").read_text()
    # it is never skipped when the upload ran, also when the upload failed half-way
    assert not steps[proof].get("continue-on-error") and steps[proof].get("if") == "${{ always() && (steps.publish.outcome == 'success' || steps.publish.outcome == 'failure' || steps.publish.outcome == 'cancelled') }}"
    assert steps[create].get("id") == "publish"


IMAGE_WORKFLOWS = [p.name for p in sorted((ROOT / ".github/workflows").glob("oci-*.yml"))
                   if "type=image,push=true" in p.read_text()]


def test_every_workflow_that_pushes_an_image_is_known_to_this_test():
    assert len(IMAGE_WORKFLOWS) >= 4
    for p in (ROOT / ".github/workflows").glob("*.yml"):
        text = p.read_text()
        if re.search(r"^\s*push:\s*true\b|type=image,push=true|docker push\b|imagetools create", text, re.M):
            assert p.name in IMAGE_WORKFLOWS, f"{p.name} pushes an image without the gate"


@pytest.mark.parametrize("name", IMAGE_WORKFLOWS)
def test_an_image_is_built_scanned_pushed_and_proven_in_that_order(name):
    for job_name, job in workflow(name)["jobs"].items():
        steps = job.get("steps") or []
        pushes = [i for i, s in enumerate(steps) if "type=image,push=true" in str((s.get("with") or {}).get("outputs"))]
        if not pushes:
            continue
        assert len(pushes) == 1
        push = pushes[0]
        gate = next(i for i, s in enumerate(steps) if "type=oci,dest=" in str((s.get("with") or {}).get("outputs")))
        scan_at = next(i for i, s in enumerate(steps) if "image_gate.py scan-layout" in str(s.get("run")))
        proof = next(i for i, s in enumerate(steps) if "image_gate.py verify-pushed" in str(s.get("run")))
        sign = next(i for i, s in enumerate(steps) if "cosign sign" in str(s.get("run")))
        assert gate < scan_at < push < proof < sign, f"{name}:{job_name}"
        strip = lambda w: {k: v for k, v in w.items() if k not in ("outputs", "provenance", "sbom")}
        assert strip(steps[gate]["with"]) == strip(steps[push]["with"]), "the gate builds from exactly the inputs that are pushed"
        assert steps[gate]["uses"] == steps[push]["uses"] and "push" not in steps[gate]["with"]["outputs"].replace("rewrite", "")
        assert steps[gate]["with"]["provenance"] is False and steps[gate]["with"]["sbom"] is False
        assert "--require-denylist" in steps[scan_at]["run"]
        assert not any(steps[i].get("continue-on-error") or steps[i].get("if") for i in (gate, scan_at, proof))


def test_the_image_gate_reads_a_layout_and_refuses_a_hit_without_writing_a_record(tmp_path):
    import image_gate

    def layout(files: dict[str, bytes]) -> Path:
        blobs = {}

        def blob(data: bytes) -> dict:
            d = "sha256:" + hashlib.sha256(data).hexdigest()
            blobs["blobs/sha256/" + d[7:]] = data
            return {"digest": d, "size": len(data)}

        manifest = {"config": blob(b'{"config": {"Env": ["APP_HOME=/app"]}}'), "layers": [blob(tar_bytes(files, mode="w:gz"))]}
        index = {"manifests": [{**blob(json.dumps(manifest).encode()), "platform": {"os": "linux", "architecture": "amd64"}}]}
        p = tmp_path / f"{len(list(tmp_path.iterdir()))}.image.tar"
        p.write_bytes(tar_bytes({"index.json": json.dumps(index).encode(), **blobs}))
        return p

    env = {"PATH": "/usr/bin:/bin"}
    run = lambda *a, **e: subprocess.run([sys.executable, "-I", str(ROOT / "scripts/release/image_gate.py"), *a], capture_output=True, text=True,
                                         env={**env, **e}, timeout=120)
    q = run("scan-layout", str(layout({"app/ok.txt": b"clean\n"})), "--record", str(tmp_path / "r.json"))
    assert q.returncode == 0, q.stdout + q.stderr
    rec = json.loads((tmp_path / "r.json").read_text())["platforms"]["linux/amd64"]
    assert rec["config"].startswith("sha256:") and len(rec["layers"]) == 1
    q = run("scan-layout", str(layout({"app/leak.txt": b"zqsynthetic\n"})), "--record", str(tmp_path / "r2.json"), PRIVACY_DENYLIST="zqsynthetic")
    assert q.returncode == 1 and not (tmp_path / "r2.json").exists() and "zqsynthetic" not in q.stdout + q.stderr
    q = run("scan-layout", str(layout({"app/ok.txt": b"clean\n"})), "--record", str(tmp_path / "r3.json"), "--require-denylist")
    assert q.returncode == 1 and "denylist" in q.stderr
