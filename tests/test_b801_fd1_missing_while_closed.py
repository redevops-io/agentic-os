"""B8-01 N-FD1: a kept key whose encrypted file is gone, read while the credential store is closed (the launcher's keychain item deleted,
locked, cancelled or denied, or a different key), is MISSING on every surface: never "Key: saved, but it cannot be read now" nor the promise
that it is used once the store opens. Its remedy says that a key can be entered again once the store is open (it cannot be while it is
closed), with the store's own remedy. A file that is there keeps the store-closed words (inaccessible), and nothing is decrypted to tell."""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from agentic_os import desktop_credentials as dc
from agentic_os import desktop_model_cli as cli
from agentic_os import installation_config as ic
from agentic_os import projects_api as pa
from agentic_os.mission import bootstrap as boot
from agentic_os.model_egress import KEY_MISSING_REMEDY, KEY_NOT_REMOVED, ModelEgress, credential_name
from tests.test_model_status_matrix import CATS, CLOSED, KEY, OTHER_KEY, ROLES, Srv, _closed, _open, quiet  # noqa: F401 - fixture


@pytest.fixture
def srv():
    s = Srv()
    yield s
    s.close()


def _gone(root, url, reader: str):
    """A row saved with a key; its key file then removed; read with the store closed (``locked``) or by a different key (``mismatch``)."""
    ctx, store = root / "context", root / "credentials"
    a = ModelEgress(ctx, credentials=_open(store)).authorize(url, categories=CATS, model="m", roles=ROLES, key=KEY)
    os.remove(store / "app" / "model" / f"{a.id}.enc")
    if reader == "mismatch":
        creds = dc.DesktopCredentials(str(store))
        creds.expect_launcher()
        assert not creds.open(OTHER_KEY, "macos-keychain")
        return ModelEgress(ctx, credentials=creds), a, ""
    return ModelEgress(ctx, credentials=_closed(store)), a, CLOSED["locked"]


def _no_saved_promise(*texts):
    blob = " ".join(str(t) for t in texts)
    assert "cannot be read now" not in blob and KEY_NOT_REMOVED not in blob and "Key: saved" not in blob, blob
    assert "it is used without being entered again" not in blob and "The saved key stays" not in blob, blob
    assert "In use" not in blob and "answered through" not in blob, blob


@pytest.mark.parametrize("reader", ["locked", "mismatch"])
def test_a_key_file_that_is_gone_is_missing_on_every_surface_while_the_store_is_closed(reader, quiet, srv, monkeypatch):
    eg, a, problem_words = _gone(quiet, srv.url, reader)
    monkeypatch.setattr(eg.credentials, "get", lambda name: pytest.fail("a closed store is never read"), raising=False)
    assert eg.key_state(a) == "missing"
    st = eg.model_status()
    e = st["endpoints"][a.id]
    assert st["selected"] == a.id and st["answering"] is None and st["problem"] == "key_missing" and e["key"] == "missing"
    assert st["words"].endswith(f"is selected, but its key is missing. {st['remedy']}")
    assert st["remedy"].startswith("It can be entered again in Settings › Models once the app's credential store is open; it is not open now.")
    assert KEY_MISSING_REMEDY not in st["remedy"]                     # "Enter the key again" alone is not possible while the store is closed
    if reader == "mismatch":
        assert eg.credentials.state()["words"] in st["remedy"]          # the store's own words for a different key (here: nothing it opens)
    assert e["problem_words"] == f"Its key is missing. {st['remedy']}"
    # Today / Summary rows, the installation status, the choice and the suite words
    rows = ic.runtime_models(eg)
    assert rows[0]["state"] == "warn" and rows[0]["detail"].startswith("Selected, but it cannot answer now: its key is missing")
    cfg = ic.InstallationConfig(egress=eg, state_dir=str(quiet / "state"))
    side = cfg.status()["models"]["problems"]["sidekick"]
    assert side.startswith("The key of the model you chose for Sidekick is missing, so no model is used.") and st["remedy"] in side
    m, words = cfg.choice("sidekick")
    assert m is None and words == side
    # Sidekick's reply for the attempt
    reply = pa._model_failure_reply(SimpleNamespace(reason="key_unavailable", detail={}), desktop=True, context=SimpleNamespace(egress=eg))
    assert reply["text"].startswith("The key kept for the model is missing, so nothing was sent to it.") and st["remedy"] in reply["text"]
    # the web Test, the launcher Test and Save's test
    tested = [eg.test(a.id)["words"], cli.handle({"op": "test", "id": a.id}, egress=eg, credentials=eg.credentials)["test"]["words"],
              eg.check_before_save(a.url, model=a.model, allow_external=True)["words"]]
    assert all(f"The key kept for this address is missing. {st['remedy']}" in t for t in tested), tested
    # the device check's key line, with the launcher's reason for the closed store when it gave one (WX-1)
    lines = boot.app_model_lines(egress=eg, keychain_problem=problem_words, key_offered=True)
    assert lines[0].endswith(f"selected in Settings › Models, but it cannot answer now: {eg.cannot_answer(a, 'key_missing')}.")
    assert "the key kept for this address is missing." in lines[1], lines[1]
    if problem_words:
        assert problem_words in lines[1]
    assert srv.auth == [], "nothing is sent for a missing key"
    _no_saved_promise(st, rows, side, reply["text"], lines, *tested)


def test_a_key_file_that_is_there_keeps_the_store_closed_words(quiet, srv):
    """The control: the file is there (IM: the keychain item deleted, the key file kept): inaccessible, as before."""
    ctx, store = quiet / "context", quiet / "credentials"
    a = ModelEgress(ctx, credentials=_open(store)).authorize(srv.url, categories=CATS, model="m", roles=ROLES, key=KEY)
    eg = ModelEgress(ctx, credentials=_closed(store))
    assert eg.key_state(a) == "inaccessible" and eg.model_status()["problem"] == "key_inaccessible"


def test_the_same_key_entered_again_answers_once_the_store_opens(quiet, srv):
    """Recovery: after the store opens, the missing key is said as missing with the plain remedy, and entering it again makes it answer."""
    eg, a, _ = _gone(quiet, srv.url, "locked")
    assert dc.feed(__import__("tests.test_model_status_matrix", fromlist=["_record"])._record(bytes(range(1, 33))), credentials=eg.credentials)
    st = eg.model_status()
    assert st["problem"] == "key_missing" and st["remedy"] == KEY_MISSING_REMEDY
    eg.authorize(a.url, categories=CATS, model="m", roles=ROLES, key=KEY)
    st = eg.model_status()
    assert st["problem"] is None and eg.test(st["selected"])["ok"] is True


def test_file_kept_reads_no_key_and_follows_no_link(tmp_path):
    root = tmp_path / "credentials"
    c = dc.DesktopCredentials(str(root))
    assert c.file_kept(credential_name("me_0123456789")) is False         # no folder at all
    d = root / "app" / "model"
    d.mkdir(parents=True)
    (d / "me_0123456789.enc").write_bytes(b"ciphertext")
    assert c.file_kept(credential_name("me_0123456789")) is True
    (tmp_path / "elsewhere.enc").write_bytes(b"x")
    os.symlink(tmp_path / "elsewhere.enc", d / "me_abcdefabcd.enc")
    assert c.file_kept(credential_name("me_abcdefabcd")) is False          # a link is never a kept key (the store refuses to read one)
    with pytest.raises(ValueError):
        c.file_kept("../escape")


@pytest.mark.parametrize("store_open", [True, False])
def test_authorizing_again_never_says_a_gone_key_file_is_kept(store_open, quiet, srv):
    """A blank re-authorize (Confirm again, a configuration change, Save anyway) keeps a saved key (S8), but a key whose file is gone is not
    kept: the new row has no key, so no screen says "Its saved key was kept." for it."""
    ctx, store = quiet / "context", quiet / "credentials"
    a = ModelEgress(ctx, credentials=_open(store)).authorize(srv.url, categories=CATS, model="m", roles=ROLES, key=KEY)
    os.remove(store / "app" / "model" / f"{a.id}.enc")
    eg = ModelEgress(ctx, credentials=_open(store) if store_open else _closed(store))
    b = eg.authorize(srv.url, categories=CATS, model="m", roles=ROLES)
    assert b.key_stored is False and eg.key_state(b) == "none_needed" and len(eg.list()) == 1
