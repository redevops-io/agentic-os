"""The Mac App Store build's credential store (agentic_os/desktop_credentials.py): the launcher's key record on stdin opens an
EncryptedFileSecretStore behind a ProductionCredentialBroker in the app's container; the internal put/get/has/delete/names API.

No Keychain is touched here: the launcher's Keychain item is tested with a fake in its own Rust tests (src/credentials_key.rs)."""
from __future__ import annotations

import base64
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from agentic_os import desktop_credentials as dc
from agentic_os import desktop_folder_grants as dfg

REPO = Path(__file__).resolve().parents[1]
KEY = bytes(range(1, 33))
OTHER = bytes(range(101, 133))


def enc(key: bytes) -> str:
    return base64.urlsafe_b64encode(key).decode().rstrip("=")


def record(key: bytes) -> bytes:
    return json.dumps({"credentials_key": enc(key)}).encode()


@pytest.fixture
def store(tmp_path):
    c = dc.DesktopCredentials(str(tmp_path / "credentials"))
    assert c.open(KEY)
    return c


# ---------------------------------------------------------------------------------------------------------------------- the record
def test_only_the_exact_record_shape_gives_a_key():
    assert dc.parse_record(record(KEY)) == KEY
    for bad in (b"", b"not json", b"[]", json.dumps({"credentials_key": enc(KEY), "x": 1}).encode(),
                json.dumps({"credentials_key": enc(KEY[:16])}).encode(), json.dumps({"credentials_key": enc(bytes(32))}).encode(),
                json.dumps({"credentials_key": enc(KEY) + "="}).encode(), json.dumps({"credentials_key": 5}).encode(),
                json.dumps({"credentials_key": base64.b64encode(bytes([0xfb]) * 32).decode()}).encode(),   # standard alphabet / padding
                json.dumps({"folder_grants": []}).encode(), b"x" * (dc.MAX_LINE + 1)):
        assert dc.parse_record(bad) is None, bad


def test_feed_consumes_key_records_only_and_opens_the_store_once(tmp_path):
    c = dc.DesktopCredentials(str(tmp_path / "c"))
    assert dc.feed(json.dumps({"folder_grants": ["/a"]}).encode() + b"\n", c) is False        # not ours: the caller hands it on
    assert dc.feed(b"garbage\n", c) is False
    assert dc.feed(json.dumps({"credentials_key": "short"}).encode(), c) is True              # meant as a key, refused, not handed on
    assert not c.available
    assert dc.feed(record(KEY) + b"\n", c) is True and c.available
    assert dc.feed(record(OTHER), c) is True                                                  # a second, different key changes nothing
    c.put("model/a", "value-1")
    assert c.get("model/a") == "value-1"
    assert c.open(KEY) is True and c.open(OTHER) is False


# ---------------------------------------------------------------------------------------------------------------------- the store
def test_nothing_works_before_the_key_arrives_and_the_words_name_no_secret(tmp_path):
    c = dc.DesktopCredentials(str(tmp_path / "c"))
    assert c.state() == {"available": False, "store": "", "words": dc.UNAVAILABLE}
    for call in (lambda: c.put("a", "v"), lambda: c.get("a"), lambda: c.has("a"), lambda: c.delete("a"), c.names, c.broker):
        with pytest.raises(dc.CredentialsUnavailable) as e:
            call()
        assert dc.store_name() in str(e.value)                   # this platform's secret store by name (B8-01 W-C2: "keychain" on macOS only)
    assert not (tmp_path / "c").exists()


def test_put_get_has_delete_and_names(store):
    assert store.names() == [] and store.get("model/me_1") is None and not store.has("model/me_1")
    store.put("model/me_1", "sk-example-0001")
    store.put("apps/slack", "xoxb-example")
    store.put("apps/slack", "xoxb-example-2")                       # replaced
    assert store.get("model/me_1") == "sk-example-0001" and store.get("apps/slack") == "xoxb-example-2"
    assert store.has("apps/slack") and store.names() == ["apps/slack", "model/me_1"]
    assert store.delete("apps/slack") is True and store.delete("apps/slack") is False
    assert store.names() == ["model/me_1"] and store.get("apps/slack") is None
    assert store.state()["available"] is True and store.state()["store"] == ""
    from agentic_os.secrets.factory import ProductionCredentialBroker
    assert isinstance(store.broker(), ProductionCredentialBroker) and store.broker().assurance_level == "production"


def test_files_are_private_ciphertext_in_a_private_directory(store):
    store.put("model/me_1", "sk-plaintext-marker-1234")
    root = Path(store.root)
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    f = root / "app" / "model" / "me_1.enc"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    raw = f.read_bytes()
    assert b"sk-plaintext-marker" not in raw and b"1234" not in raw and len(raw) > 12 + 16


def test_a_different_key_is_detected_and_never_opens_the_store_as_if_it_were_empty(tmp_path):
    a = dc.DesktopCredentials(str(tmp_path / "c"))
    a.open(KEY)
    a.put("model/me_1", "sk-one")
    a.put("apps/twenty", "tk-one")
    saved = sorted((p, p.read_bytes()) for p in (tmp_path / "c").rglob("*.enc"))
    b = dc.DesktopCredentials(str(tmp_path / "c"))                 # for example: the Keychain item was replaced, a new key was made
    assert b.open(OTHER) is False and b.available is False
    st = b.state()
    assert st["problem"] == "key_mismatch" and st["words"] == dc.KEY_MISMATCH and "Nothing was changed" in st["words"]
    with pytest.raises(dc.CredentialsUnavailable) as e:
        b.put("model/me_1", "sk-two")
    assert str(e.value) == dc.KEY_MISMATCH
    assert sorted((p, p.read_bytes()) for p in (tmp_path / "c").rglob("*.enc")) == saved, "nothing was written over them"
    assert b.open(KEY) is True and b.get("model/me_1") == "sk-one" and "problem" not in b.state()   # the right key still opens them


def test_one_saved_credential_that_opens_is_enough_and_an_empty_store_opens_with_any_key(tmp_path):
    c = dc.DesktopCredentials(str(tmp_path / "c"))
    assert c.open(OTHER) is True                                    # nothing saved yet: no mismatch to detect
    c.put("apps/old", "tk-old")
    d = dc.DesktopCredentials(str(tmp_path / "c"))
    d.open(KEY)                                                     # refused: the one record does not open with KEY
    assert d.available is False
    e = dc.DesktopCredentials(str(tmp_path / "c"))
    e.open(OTHER)
    e.put("model/me_1", "sk-one")
    (tmp_path / "c" / "app" / "apps" / "broken.enc").write_bytes(b"\x00" * 40)
    (tmp_path / "c" / "app" / "apps" / "broken.enc").chmod(0o600)
    f = dc.DesktopCredentials(str(tmp_path / "c"))
    assert f.open(OTHER) is True and f.get("model/me_1") == "sk-one"   # a corrupt file does not hide the ones that open


def test_a_different_key_is_refused_even_before_any_credential_is_saved(tmp_path):
    """Release gate check 10.1: a sidecar started with another store key, with no record saved yet (or every record deleted), used to say
    available and save new keys under the wrong key. The key check value beside the records keeps it closed."""
    a = dc.DesktopCredentials(str(tmp_path / "c"))
    assert a.open(KEY) is True
    check = (tmp_path / "c" / dc.CHECK_FILE)
    before = check.read_bytes()
    a.put("model/me_1", "sk-one")
    assert a.delete("model/me_1") is True                          # nothing saved any more
    b = dc.DesktopCredentials(str(tmp_path / "c"))
    assert b.open(OTHER) is False and b.available is False
    assert b.state()["problem"] == "key_mismatch" and b.state()["available"] is False
    with pytest.raises(dc.CredentialsUnavailable) as e:
        b.put("model/me_2", "sk-wrong-key")
    # nothing is saved, so the words say how to start again (review N1), never "restore it"
    assert str(e.value) == dc.KEY_LOST_NOTHING_SAVED.format(root=str(tmp_path / "c")) == b.state()["words"]
    assert not list((tmp_path / "c").rglob("*.enc")) and check.read_bytes() == before
    assert dc.DesktopCredentials(str(tmp_path / "c")).open(KEY) is True


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_the_key_check_value_is_private_reveals_nothing_and_is_never_replaced(tmp_path):
    c = dc.DesktopCredentials(str(tmp_path / "c"))
    c.open(KEY)
    check = tmp_path / "c" / dc.CHECK_FILE
    raw = check.read_bytes()
    assert stat.S_IMODE(check.stat().st_mode) == 0o600 and raw.startswith(b"v1:") and len(raw.strip()) == 3 + 64
    assert KEY not in raw and enc(KEY).encode() not in raw and KEY.hex().encode() not in raw
    assert dc._write_key_check(str(tmp_path / "c"), OTHER) == "mismatch" and check.read_bytes() == raw     # create-only
    assert not [p for p in (tmp_path / "c").iterdir() if p.name.endswith(".tmp")]


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes and links")
@pytest.mark.parametrize("spoil", ["others_can_read", "link", "garbage", "folder", "too_long"])
def test_a_key_check_that_cannot_be_trusted_keeps_the_store_closed(tmp_path, spoil):
    root = tmp_path / "c"
    dc.DesktopCredentials(str(root)).open(KEY)
    check = root / dc.CHECK_FILE
    if spoil == "others_can_read":
        check.chmod(0o644)
    elif spoil == "link":
        real = tmp_path / "elsewhere"
        real.write_bytes(check.read_bytes())
        real.chmod(0o600)
        check.unlink()
        check.symlink_to(real)
    elif spoil == "garbage":
        check.write_bytes(b"not a check value")
    elif spoil == "folder":
        check.unlink()
        check.mkdir(mode=0o700)
    elif spoil == "too_long":
        check.write_bytes(check.read_bytes() * 10)
    c = dc.DesktopCredentials(str(root))
    assert c.open(KEY) is False and c.state()["problem"] == "key_mismatch"


def test_a_store_saved_before_the_check_value_existed_gets_one_only_from_the_key_that_opens_it(tmp_path):
    root = tmp_path / "c"
    a = dc.DesktopCredentials(str(root))
    a.open(KEY)
    a.put("model/me_1", "sk-one")
    (root / dc.CHECK_FILE).unlink()                                # as an earlier build left it
    assert dc.DesktopCredentials(str(root)).open(OTHER) is False
    assert not (root / dc.CHECK_FILE).exists()                     # the wrong key never writes its check value
    b = dc.DesktopCredentials(str(root))
    assert b.open(KEY) is True and b.get("model/me_1") == "sk-one" and (root / dc.CHECK_FILE).exists()
    assert dc.DesktopCredentials(str(root)).open(OTHER) is False


def test_two_processes_with_different_keys_on_an_empty_store_never_both_open(tmp_path):
    import threading
    root = tmp_path / "c"
    root.mkdir(mode=0o700)
    results = {}
    go = threading.Barrier(2)

    def run(name, key):
        c = dc.DesktopCredentials(str(root))
        go.wait()
        results[name] = c.open(key)

    ts = [threading.Thread(target=run, args=("a", KEY)), threading.Thread(target=run, args=("b", OTHER))]
    [t.start() for t in ts]
    [t.join(10) for t in ts]
    assert sorted(results.values()) == [False, True]


@pytest.mark.parametrize("name", ["", "A", "../x", "a/../b", "/a", "a/", ".a", "-a", "a b", "a\nb", "a/b/c/d/e", "x" * 64, None, 5])
def test_bad_names_are_refused(store, name):
    with pytest.raises(ValueError):
        store.put(name, "v")
    with pytest.raises(ValueError):
        store.get(name)


@pytest.mark.parametrize("value", ["", "a\x00b", "x" * (dc.MAX_VALUE + 1), b"bytes", None])
def test_bad_values_are_refused_without_echoing_them(store, value):
    with pytest.raises(ValueError) as e:
        store.put("model/me_1", value)
    assert "x" * 50 not in str(e.value) and "a\x00b" not in str(e.value)


def test_a_symlinked_entry_is_neither_listed_nor_read(store, tmp_path):
    store.put("model/me_1", "sk-one")
    outside = tmp_path / "outside.enc"
    outside.write_bytes((Path(store.root) / "app" / "model" / "me_1.enc").read_bytes())
    os.symlink(outside, Path(store.root) / "app" / "model" / "evil.enc")
    assert store.names() == ["model/me_1"] and store.get("model/evil") is None


def test_the_default_place_is_beside_the_authority_directory_in_the_container():
    home = "/Users/x/Library/Containers/io.example/Data"
    root = dc.default_root({}, home=home, platform="darwin")
    assert root == home + "/Library/Application Support/io.redevops.agentic-apps/credentials"


def test_on_windows_the_default_place_is_absolute_when_no_platform_is_passed(monkeypatch):
    """The store opened by the launcher's key calls default_root() with no arguments. On Windows that chose posixpath, whose dirname of a
    backslash path is "", so the root was the relative "credentials" in the working directory: Access is denied from C:\\Windows\\System32
    (the sidecar stopped seconds after "Running at"), or a store inside the install folder from a shortcut (B02 of the 0.1.12 black-box run)."""
    import ntpath
    from agentic_os import desktop_profile, desktop_sources  # noqa: F401 - imported before sys.platform is patched (their imports read it)
    monkeypatch.setattr(sys, "platform", "win32")
    root = dc.default_root({"LOCALAPPDATA": r"C:\Users\t\AppData\Local"}, home=r"C:\Users\t")
    assert root == r"C:\Users\t\AppData\Local\io.redevops.agentic-apps\credentials"
    assert ntpath.isabs(root)
    assert root == dc.default_root({"LOCALAPPDATA": r"C:\Users\t\AppData\Local"}, home=r"C:\Users\t", platform="win32")


def test_the_default_place_is_absolute_on_this_platform():
    assert os.path.isabs(dc.default_root())


# ---------------------------------------------------------------------------------------------------------------------- the sidecar entry
def _entry():
    import importlib.util
    spec = importlib.util.spec_from_file_location("_sidecar_main_credentials", REPO / "packaging" / "sidecar_main.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("argv,action", [
    (["serve", "--exit-on-stdin-eof", "--credentials-key-on-stdin"], "serve"),
    (["serve", "--exit-on-stdin-eof", "--folder-grants-on-stdin", "--credentials-key-on-stdin"], "serve"),
    (["serve", "--credentials-key-on-stdin"], "error"),
    (["serve", "--folder-grants-on-stdin", "--credentials-key-on-stdin"], "error"),
    (["bootstrap", "--credentials-key-on-stdin"], "error"),
])
def test_the_key_flag_needs_the_tether(argv, action):
    assert _entry().parse_args(argv)[0] == action


def _watch(monkeypatch, tmp_path, data: bytes, folder_grants: bool, credentials: bool):
    mod = _entry()
    g = dfg.FolderGrants(realpath=lambda p: p)
    c = dc.DesktopCredentials(str(tmp_path / "c"))
    monkeypatch.setattr(dfg, "GRANTS", g)
    monkeypatch.setattr(dc, "CREDENTIALS", c)
    r, wfd = os.pipe()
    raised = []
    monkeypatch.setattr(mod.signal, "raise_signal", lambda s: raised.append(s))
    real_read = os.read
    monkeypatch.setattr(mod.os, "read", lambda fd, n: real_read(r if fd == 0 else fd, n))
    os.write(wfd, data)
    os.close(wfd)
    mod._watch_stdin(folder_grants, credentials)
    os.close(r)
    assert len(raised) == 1
    return g, c


def test_the_key_record_opens_the_store_and_never_empties_the_folder_grants(monkeypatch, tmp_path):
    grants = json.dumps({"folder_grants": ["/a/b"]}).encode()
    g, c = _watch(monkeypatch, tmp_path, record(KEY) + b"\n" + grants + b"\n" + record(OTHER) + b"\n", True, True)
    assert c.available and g.roots() == ("/a/b",)
    c.put("model/x", "v")
    assert c.get("model/x") == "v"


def test_without_the_flag_a_key_record_is_not_accepted(monkeypatch, tmp_path):
    g, c = _watch(monkeypatch, tmp_path, record(KEY) + b"\n", True, False)
    assert not c.available and g.active and g.roots() == ()          # a record the grants do not know empties them (fail closed)
    g, c = _watch(monkeypatch, tmp_path, json.dumps({"folder_grants": ["/a"]}).encode() + b"\n", False, True)
    assert not c.available and not g.active                          # without its flag, a grants line is not applied


def test_a_store_that_cannot_be_opened_does_not_end_the_tether(monkeypatch, tmp_path):
    """An error while the key record opens the store (here Windows' "Access is denied") leaves the store closed and the server running: the
    tether ends only at end of file. Before the fix the OSError reached the read loop's broken-pipe handler and stopped the server at once."""
    import threading
    mod = _entry()
    c = dc.DesktopCredentials(str(tmp_path / "c"))

    def refuse(key, store=""):
        raise PermissionError(13, "Access is denied", "credentials")
    monkeypatch.setattr(c, "open", refuse)
    monkeypatch.setattr(dc, "CREDENTIALS", c)
    r, wfd = os.pipe()
    raised = []
    monkeypatch.setattr(mod.signal, "raise_signal", lambda s: raised.append(s))
    real_read = os.read
    monkeypatch.setattr(mod.os, "read", lambda fd, n: real_read(r if fd == 0 else fd, n))
    t = threading.Thread(target=mod._watch_stdin, args=(False, True), daemon=True)
    t.start()
    os.write(wfd, record(KEY) + b"\n")
    t.join(1.0)
    assert t.is_alive() and raised == [], "a store that cannot be opened must not stop the server"
    os.close(wfd)
    t.join(10)
    os.close(r)
    assert not t.is_alive() and len(raised) == 1 and not c.available


def test_a_real_process_gets_the_key_on_stdin_only(tmp_path):
    """A separate interpreter runs the entry's own tether thread on its real fd 0 and then uses the store; the key is in no argument and in
    no environment variable of that process."""
    code = (
        "import sys, os, threading, time\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from agentic_os import desktop_credentials as dc\n"
        f"dc.CREDENTIALS = dc.DesktopCredentials({str(tmp_path / 'c')!r})\n"
        "import runpy, signal\n"
        "mod = runpy.run_path(sys.argv[1], run_name='_entry')\n"
        "def stop(*a):\n"
        "    dc.CREDENTIALS.put('model/x', 'v1'); print('available', dc.CREDENTIALS.available, dc.CREDENTIALS.get('model/x'), flush=True); os._exit(0)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "t = threading.Thread(target=mod['_watch_stdin'], args=(False, True), daemon=True)\n"
        "t.start(); t.join(10); time.sleep(5)\n"
    )
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "LANG": "C"}
    p = subprocess.Popen([sys.executable, "-I", "-c", code, str(REPO / "packaging" / "sidecar_main.py")], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=tmp_path)
    out, err = p.communicate(record(KEY) + b"\n", timeout=60)
    assert out.decode().split() == ["available", "True", "v1"], (out, err)
    assert enc(KEY).encode() not in err


# ---------------------------------------------------------------------------------------------------------------------- the launcher
def test_the_launcher_sends_the_key_first_in_every_flavour():
    rs = (REPO / "deploy" / "launcher" / "src-tauri" / "src" / "main.rs").read_text(encoding="utf-8")
    assert rs.count('"--credentials-key-on-stdin"') == 1
    assert '\n    cmd.arg("--credentials-key-on-stdin");' in rs and ')]\n    cmd.arg("--credentials-key-on-stdin");' not in rs
    start = rs.split("async fn start_native")[1].split("async fn stop_native")[0]
    key_at = start.index("key.record_line(*kind)")
    # every flavour: the key is read before the server lock is taken, off the async runtime (a keyring prompt may wait for the person)
    assert "\n    let key = credentials_master_key_async(&app).await;" in start and ")]\n    let key = credentials_master_key_async" not in start
    assert start.index("credentials_master_key_async(&app).await") < start.index("let mut guard = server.lock();")
    assert "\n    if let Ok((key, kind)) = &key {" in start and ")]\n    if let Ok((key, kind))" not in start
    assert key_at < start.index("send_line(&folders_record(&app))")   # the chosen folders (Store build, snap) follow the key
    waited = rs.split("async fn credentials_master_key_async")[1].split("\n}\n")[0]
    assert "std::thread::spawn" in waited and "recv_timeout(KEY_WAIT)" in waited and "spawn_blocking" in waited
    helper = rs.split("fn credentials_master_key")[1].split("\n}\n")[0]
    assert "credentials_key::obtain_for_platform(&dir)" in helper and "Cache" in helper and "app_data_dir()" in helper
    assert "\nmod credentials_key;" in rs and ')]\nmod credentials_key;' not in rs
    key_rs = (REPO / "deploy" / "launcher" / "src-tauri" / "src" / "credentials_key.rs").read_text(encoding="utf-8").split("#[cfg(test)]\nmod tests")[0]
    keychain = key_rs.split("mod keychain {")[1].split("\n}\n")[0]
    assert '#[cfg(target_os = "macos")]\nmod keychain {' in key_rs
    assert "SecItemCopyMatching" in keychain and "SecItemAdd" in keychain and '#[link(name = "Security", kind = "framework")]' in keychain
    assert "kSecAttrSynchronizable" not in key_rs and "kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly" in keychain
    credman = key_rs.split("mod credman {")[1].split("\n}\n")[0]
    assert '#[cfg(windows)]\nmod credman {' in key_rs and "CredReadW" in credman and "CredWriteW" in credman and "CRED_TYPE_GENERIC" in credman
    ss = key_rs.split("mod secret_service {")[1]
    assert '#[cfg(target_os = "linux")]\nmod secret_service {' in key_rs and '"org.freedesktop.secrets"' in ss and '("plain", Variant(""))' in ss
    # never through a command (the `security` CLI, secret-tool), a log or the page; the environment only for the debug-build
    # scratch name; a file only as the Linux key file
    for word in ("Command", "set_var", "println!", "eprintln!", "tauri::command"):
        assert word not in key_rs, word
    # the environment is read for the debug-only scratch name and to find the sidecar's credentials folder the way the sidecar does
    assert key_rs.count("std::env") == 3 and "cfg!(debug_assertions), std::env::var(OVERRIDE_ENV)" in key_rs
    assert "records_dir_for(std::env::consts::OS, &|k| std::env::var(k).ok())" in key_rs
    fs_users = [part.split("\n")[0] for part in key_rs.split("\nimpl ")[1:] if "std::fs" in part.split("\n}\n")[0]]
    assert fs_users == ["Place {", "KeyFileItem {", "KeyItem for KeyFileItem {"], fs_users
    # the store kind travels with the key, and the Store build keeps the item it always had
    assert 'pub const MAS_SERVICE: &str = "io.redevops.agentic-apps.credentials";' in key_rs
    assert "obj.insert(STORE_KEY.to_string(), serde_json::Value::String(kind.as_str().to_string()));" in key_rs
    assert "take_and_zero(&mut obj, RECORD_KEY);" in key_rs          # the map's copy of the key is zeroed (review F7)

def test_a_lost_key_with_nothing_saved_says_how_to_start_again_and_the_reset_works(tmp_path):
    """Review N1 (S3): the store was set up with key A, nothing is saved any more, and A is gone for good (the app's data restored on a new
    computer, the keychain item deleted). Every other key is refused, with words that name the folder and say nothing is lost; moving the
    folder away (what the words say) sets up a new store with the new key."""
    root = tmp_path / "c"
    a = dc.DesktopCredentials(str(root))
    a.open(KEY)
    for new in (OTHER, bytes(range(201, 233))):
        b = dc.DesktopCredentials(str(root))
        assert b.open(new) is False
        words = b.state()["words"]
        assert str(root) in words and "nothing is lost" in words and "restore" not in words
    root.rename(tmp_path / "c.set-aside")                                  # the reset the words describe
    c = dc.DesktopCredentials(str(root))
    assert c.open(OTHER) is True
    c.put("model/me_1", "sk-new")
    assert dc.DesktopCredentials(str(root)).open(OTHER) is True


def test_a_lost_key_with_saved_keys_keeps_the_mismatch_words(tmp_path):
    root = tmp_path / "c"
    a = dc.DesktopCredentials(str(root))
    a.open(KEY)
    a.put("model/me_1", "sk-one")
    b = dc.DesktopCredentials(str(root))
    assert b.open(OTHER) is False and b.state()["words"] == dc.KEY_MISMATCH


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_saved_keys_that_are_not_private_never_let_another_key_set_up_the_store(tmp_path):
    """Review N2 (S4): records under key A whose files others can read (a restore or copy tool), and no check value (an earlier build): key B
    used to open the store, save under B and lock A out. Now the store stays closed and the words say how to fix the files."""
    root = tmp_path / "c"
    a = dc.DesktopCredentials(str(root))
    a.open(KEY)
    a.put("apps/slack", "tk-one")
    (root / dc.CHECK_FILE).unlink()
    rec = root / "app" / "apps" / "slack.enc"
    rec.chmod(0o644)
    b = dc.DesktopCredentials(str(root))
    assert b.open(OTHER) is False and b.state()["words"] == dc.RECORDS_NOT_PRIVATE.format(root=str(root))
    assert not (root / dc.CHECK_FILE).exists() and sorted(p.name for p in root.rglob("*.enc")) == ["slack.enc"]
    rec.chmod(0o600)
    c = dc.DesktopCredentials(str(root))
    assert c.open(KEY) is True and c.get("apps/slack") == "tk-one"


def test_without_hard_links_the_check_value_is_still_written_and_the_right_key_opens(tmp_path, monkeypatch):
    """Review N3: a file system without hard links used to make every open fail as "a different key"."""
    import errno

    def no_links(*a, **k):
        raise OSError(errno.EPERM, "hard links are not supported here")
    monkeypatch.setattr(dc.os, "link", no_links)
    root = tmp_path / "c"
    a = dc.DesktopCredentials(str(root))
    assert a.open(KEY) is True and (root / dc.CHECK_FILE).read_bytes().startswith(b"v1:")
    assert dc.DesktopCredentials(str(root)).open(KEY) is True
    assert dc.DesktopCredentials(str(root)).open(OTHER) is False
    assert not [p for p in root.iterdir() if p.name.endswith(".tmp")]


def test_an_empty_check_value_left_by_an_interrupted_write_is_set_up_again_only_while_nothing_is_saved(tmp_path):
    root = tmp_path / "c"
    root.mkdir(mode=0o700)
    (root / dc.CHECK_FILE).write_bytes(b"")
    os.chmod(root / dc.CHECK_FILE, 0o600)
    assert dc.DesktopCredentials(str(root)).open(KEY) is True and (root / dc.CHECK_FILE).read_bytes().startswith(b"v1:")
    a = dc.DesktopCredentials(str(root))
    a.open(KEY)
    a.put("model/me_1", "sk-one")
    (root / dc.CHECK_FILE).write_bytes(b"")
    assert dc.DesktopCredentials(str(root)).open(OTHER) is False                       # records exist: the empty check decides nothing
    assert dc.DesktopCredentials(str(root)).open(KEY) is True


def test_local_approval_uses_checked_key_and_respects_configured_secret(tmp_path, monkeypatch):
    from agentic_os.mission import approval
    from agentic_os.secrets import bootstrap

    monkeypatch.setattr(bootstrap, "managed_secret", lambda name: "")
    root = str(tmp_path / "store")
    first = dc.DesktopCredentials(root)
    monkeypatch.setattr(dc, "CREDENTIALS", first)
    assert not approval._managed()
    assert first.open(KEY)
    value = approval._managed()
    assert len(value) == 64 and value != KEY.hex()
    assert not first.names()
    restarted = dc.DesktopCredentials(root)
    monkeypatch.setattr(dc, "CREDENTIALS", restarted)
    assert not restarted.open(OTHER)
    assert not approval._managed()
    assert restarted.open(KEY)
    assert approval._managed() == value
    monkeypatch.setattr(bootstrap, "managed_secret", lambda name: "configured")
    assert approval._managed() == "configured"


def test_a_strict_snap_says_its_confinement_keeps_it_from_the_keyring_not_that_there_is_none(monkeypatch, tmp_path):
    """The snap has no password-manager-service plug: a keyring may be running and unlocked, the snap just may not use it (SNAP-m1)."""
    c = dc.DesktopCredentials(str(tmp_path / "c"))
    assert c.open(KEY, "key-file")
    monkeypatch.setattr(dc, "snap_confined", lambda: False)
    assert "no keyring service" in c.state()["words"]
    monkeypatch.setattr(dc, "snap_confined", lambda: True)
    w = c.state()["words"]
    assert "not allowed to use your desktop's keyring" in w and "no keyring service" not in w and "Anyone who can read your files" in w


def test_snap_confinement_is_read_from_the_kernel_label_only_on_linux(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    assert dc.snap_confined() is False
