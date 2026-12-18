"""The delegation roles file on Windows: the POSIX owner and mode checks are skipped there, everything else holds.

Windows has no POSIX owners or modes: ``os.stat`` reports every directory as 0o777 and a file as 0o666 or, when read-only, 0o444. So the
check that no directory above the roles file may be written by its group or by others refused every roles file on Windows. On Windows
the roles file and its folder are protected by access control lists instead. This file runs on the Linux gate and in the Windows job of
the tests workflow. The tests that force the Windows branch on POSIX set ``os.name`` only around the call.

Synthetic file contents and ids; scratch directories only.
"""
from __future__ import annotations

import json
import os
import sys

import pytest

from agentic_os.agent_gateway import delegation
from agentic_os.agent_gateway.delegation import roles_from_file

WINDOWS = sys.platform.startswith("win")
GOOD = {"shop-1": {"person-ops-1": "merchant_admin"}}
EVIL = {"shop-1": {"person-mallory": "merchant_admin"}}
DUPLICATE = '{"shop-1": {"person-ops-1": "merchant_admin", "person-ops-1": "viewer"}}'


def _write(path, body, mode=0o600):
    path.write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")
    path.chmod(mode)
    return path


def _as_windows(monkeypatch, path):
    """``roles_from_file`` with ``os.name`` set to ``"nt"`` for the call only (``os.path`` stays the real one)."""
    with monkeypatch.context() as m:
        m.setattr(os, "name", "nt")
        assert not delegation._posix_permissions()
        return roles_from_file(str(path))


# ── on the real system: Linux, macOS and, in the Windows job, Windows ─────────────────────────────────────────────────
def test_a_valid_roles_file_in_a_fresh_folder_loads(tmp_path):
    """The OI-3 regression: on Windows this raised "must not be writable by its group or other users" for every directory."""
    d = tmp_path / "conf"
    d.mkdir()
    target = _write(d / "roles.json", GOOD)
    roles = roles_from_file(str(target))
    assert roles("person-ops-1", "shop-1") == "merchant_admin" and roles("person-mallory", "shop-1") == ""


def test_a_read_only_roles_file_loads(tmp_path):
    target = _write(tmp_path / "roles.json", GOOD, 0o400)
    try:
        assert roles_from_file(str(target))("person-ops-1", "shop-1") == "merchant_admin"
    finally:
        target.chmod(0o600)


def test_a_person_named_twice_is_still_refused(tmp_path):
    with pytest.raises(ValueError, match="twice"):
        roles_from_file(str(_write(tmp_path / "roles.json", DUPLICATE)))


def test_a_file_renamed_over_the_open_one_is_never_read(tmp_path, monkeypatch):
    """On POSIX the rename succeeds and the open descriptor still reads the old file; on Windows the rename itself is refused while the
    file is open. Either way the file read is the one opened."""
    target = _write(tmp_path / "roles.json", GOOD)
    evil = _write(tmp_path / "evil.json", EVIL)
    real_open = os.open
    renamed = []

    def open_then_swap(path, *a, **k):
        fd = real_open(path, *a, **k)
        if os.fspath(path) == os.path.realpath(target):
            try:
                os.replace(evil, target)
                renamed.append(True)
            except PermissionError:
                renamed.append(False)                                           # Windows: no delete sharing on the open file
        return fd
    monkeypatch.setattr(os, "open", open_then_swap)
    roles = roles_from_file(str(target))
    assert renamed == [not WINDOWS]
    assert roles("person-ops-1", "shop-1") == "merchant_admin" and roles("person-mallory", "shop-1") == ""


@pytest.mark.skipif(not WINDOWS, reason="Windows only: a file there is writable unless it is read-only")
def test_on_windows_a_writable_roles_file_loads(tmp_path):
    target = tmp_path / "roles.json"
    target.write_text(json.dumps(GOOD), encoding="utf-8")
    assert roles_from_file(str(target))("person-ops-1", "shop-1") == "merchant_admin"


# ── the Windows branch, forced on POSIX ──────────────────────────────────────────────────────────────────────────────
@pytest.mark.skipif(WINDOWS, reason="forces the Windows branch on POSIX")
def test_forced_windows_loads_a_file_posix_would_refuse(tmp_path, monkeypatch):
    """A folder anyone may write, a file anyone may write, owned by someone else: every POSIX check would refuse it."""
    d = tmp_path / "conf"
    d.mkdir()
    target = _write(d / "roles.json", GOOD, 0o666)
    d.chmod(0o777)
    me = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: me + 4242)
    try:
        roles = _as_windows(monkeypatch, target)
    finally:
        d.chmod(0o700)
    assert roles("person-ops-1", "shop-1") == "merchant_admin" and roles("person-mallory", "shop-1") == ""


@pytest.mark.skipif(WINDOWS, reason="forces the Windows branch on POSIX")
def test_forced_windows_still_refuses_duplicates_and_what_is_not_a_regular_file(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="twice"):
        _as_windows(monkeypatch, _write(tmp_path / "dup.json", DUPLICATE, 0o666))
    fifo = tmp_path / "roles.fifo"
    os.mkfifo(fifo, 0o600)
    with pytest.raises(ValueError, match="regular file"):
        _as_windows(monkeypatch, fifo)


@pytest.mark.skipif(WINDOWS, reason="forces the Windows branch on POSIX")
def test_forced_windows_still_reads_the_descriptor_it_checked(tmp_path, monkeypatch):
    target = _write(tmp_path / "roles.json", GOOD)
    seen = []
    real_fstat = os.fstat

    def fstat(fd):
        seen.append(fd)
        return real_fstat(fd)
    monkeypatch.setattr(os, "fstat", fstat)
    assert _as_windows(monkeypatch, target)("person-ops-1", "shop-1") == "merchant_admin"
    assert seen


# ── POSIX unchanged ──────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.skipif(WINDOWS, reason="POSIX modes and owners")
def test_on_posix_the_same_files_are_still_refused(tmp_path, monkeypatch):
    assert delegation._posix_permissions()
    d = tmp_path / "conf"
    d.mkdir()
    target = _write(d / "roles.json", GOOD)
    d.chmod(0o777)
    try:
        with pytest.raises(ValueError, match="directory"):
            roles_from_file(str(target))
    finally:
        d.chmod(0o700)
    target.chmod(0o666)
    with pytest.raises(ValueError, match="writable"):
        roles_from_file(str(target))
    target.chmod(0o600)
    me = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: me + 4242)
    with pytest.raises(ValueError, match="owned"):
        roles_from_file(str(target))
