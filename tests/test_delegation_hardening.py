"""Delegation follow-ups F-1 to F-3: more money words and spellings in the contract mirror (the CUSTOMER_FACING allow-list stays the hard
guard), and the role registry file read from the descriptor that was checked, inside directories nobody else can write.

Synthetic file contents and ids; scratch directories only.
"""
from __future__ import annotations

import json
import os
import stat
import sys

import pytest

from agentic_os.agent_gateway.delegation import roles_from_file
from agentic_os.agent_gateway.delegation_contract import is_money_action
from tests._delegation_golden import ACTIONS, MONEY_NAMES, MONEY_TEXT, NOT_MONEY

POSIX = pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX modes and owners")
GOOD = {"shop-1": {"person-ops-1": "merchant_admin"}}
EVIL = {"shop-1": {"person-ops-1": "merchant_admin", "person-mallory": "merchant_admin"}}


# ── F-1: money words ──────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("name", MONEY_NAMES + MONEY_TEXT)
def test_f1_other_money_words_spellings_and_languages_are_money(name):
    assert is_money_action(name)


@pytest.mark.parametrize("name", ["retail.claim.make-whole", "retail.claim.MakeWhole", "retail.claim.r3fund", "retail.claim.Rückerstattung",
                                  "retail.claim.re­fund", "orders.sendPay", "retail.claim.ｍａｋｅ－ｗｈｏｌｅ"])
def test_f1_separators_camel_case_accents_and_lookalike_digits_do_not_hide_a_money_word(name):
    assert is_money_action(name)


@pytest.mark.parametrize("name", ACTIONS + NOT_MONEY)
def test_f1_the_customer_facing_actions_and_their_neighbours_move_no_money(name):
    assert not is_money_action(name)


def test_f1_the_customer_facing_allow_list_is_still_the_hard_guard():
    from agentic_os.agent_gateway.delegation_contract import MONEY_TOKENS
    from agentic_os.agent_gateway.principals import CUSTOMER_FACING
    assert CUSTOMER_FACING and not any(is_money_action(a) for a in CUSTOMER_FACING)
    assert len(MONEY_TOKENS) == len(set(MONEY_TOKENS))


# ── F-2: the checked descriptor is the one read ──────────────────────────────────────────────────────────────────────
def _write(path, body, mode=0o600):
    path.write_text(json.dumps(body), encoding="utf-8")
    path.chmod(mode)
    return path


@POSIX
def test_f2_a_file_swapped_in_after_the_open_is_never_read(tmp_path, monkeypatch):
    target = _write(tmp_path / "roles.json", GOOD)
    evil = _write(tmp_path / "evil.json", EVIL, 0o666)
    real_open = os.open

    def open_then_swap(path, *a, **k):
        fd = real_open(path, *a, **k)
        if os.fspath(path) == str(target):
            os.replace(evil, target)                                            # the attacker renames over it right after the open
        return fd
    monkeypatch.setattr(os, "open", open_then_swap)
    roles = roles_from_file(str(target))
    assert roles("person-ops-1", "shop-1") == "merchant_admin" and roles("person-mallory", "shop-1") == ""


@POSIX
def test_f2_a_file_swapped_in_after_a_stat_of_its_path_is_never_read(tmp_path, monkeypatch):
    """The stat-then-open window of the review: a check made on the path, then a rename over it. The kernel no longer checks the path."""
    target = _write(tmp_path / "roles.json", GOOD)
    evil = _write(tmp_path / "evil.json", EVIL, 0o666)
    real_stat = os.stat

    def stat_then_swap(path, *a, **k):
        st = real_stat(path, *a, **k)
        if os.fspath(path) == str(target) and evil.exists():
            os.replace(evil, target)
        return st
    monkeypatch.setattr(os, "stat", stat_then_swap)
    try:
        roles = roles_from_file(str(target))
    except ValueError:
        return                                                                 # refused: the file read was the world-writable one
    assert roles("person-mallory", "shop-1") == ""


@POSIX
def test_f2_the_checks_are_made_on_the_open_descriptor(tmp_path, monkeypatch):
    target = _write(tmp_path / "roles.json", GOOD)
    seen = []
    real_fstat = os.fstat

    def fstat(fd):
        seen.append(fd)
        return real_fstat(fd)
    monkeypatch.setattr(os, "fstat", fstat)
    assert roles_from_file(str(target))("person-ops-1", "shop-1") == "merchant_admin"
    assert seen


@POSIX
def test_f2_a_fifo_is_refused_without_blocking(tmp_path):
    fifo = tmp_path / "roles.fifo"
    os.mkfifo(fifo, 0o600)
    with pytest.raises(ValueError, match="regular file"):
        roles_from_file(str(fifo))


# ── F-3: the directories above it and the owner ──────────────────────────────────────────────────────────────────────
@POSIX
@pytest.mark.parametrize("mode", [0o777, 0o770, 0o757, 0o727])
def test_f3_a_directory_others_may_write_is_refused(tmp_path, mode):
    d = tmp_path / "conf"
    d.mkdir()
    target = _write(d / "roles.json", GOOD)
    d.chmod(mode)
    try:
        with pytest.raises(ValueError, match="directory"):
            roles_from_file(str(target))
    finally:
        d.chmod(0o700)


@POSIX
def test_f3_a_directory_above_the_parent_is_checked_too(tmp_path):
    top = tmp_path / "top"
    (top / "conf").mkdir(parents=True)
    target = _write(top / "conf" / "roles.json", GOOD)
    top.chmod(0o777)
    try:
        with pytest.raises(ValueError, match="directory"):
            roles_from_file(str(target))
    finally:
        top.chmod(0o700)


@POSIX
def test_f3_a_sticky_shared_directory_is_accepted(tmp_path):
    d = tmp_path / "shared"
    d.mkdir()
    target = _write(d / "roles.json", GOOD)
    d.chmod(0o1777)
    try:
        assert roles_from_file(str(target))("person-ops-1", "shop-1") == "merchant_admin"
    finally:
        d.chmod(0o700)


@POSIX
def test_f3_a_file_or_directory_owned_by_another_user_is_refused(tmp_path, monkeypatch):
    target = _write(tmp_path / "roles.json", GOOD)
    me = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: me + 4242)                      # the process now runs as someone else
    with pytest.raises(ValueError, match="owned"):
        roles_from_file(str(target))


@POSIX
def test_f3_a_symlink_into_a_writable_directory_is_judged_on_where_it_points(tmp_path):
    d = tmp_path / "open"
    d.mkdir()
    real = _write(d / "roles.json", GOOD)
    link = tmp_path / "roles-link.json"
    link.symlink_to(real)
    d.chmod(0o777)
    try:
        with pytest.raises(ValueError, match="directory"):
            roles_from_file(str(link))
    finally:
        d.chmod(0o700)
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
