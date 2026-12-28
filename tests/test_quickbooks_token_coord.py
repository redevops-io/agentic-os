"""Safe refresh-token rotation across processes (local file lock + sequence CAS, Vault KV v2 PATCH with cas and a lease), a crash between
Intuit's answer and the store write, and the Vault migration. Intuit and Vault are synthetic fakes: fixture-tested, not live-verified."""
from __future__ import annotations

import json
import os
import stat
import threading
import time
import urllib.parse

import pytest

from agentic_os.integration.providers import quickbooks_core as core
from agentic_os.integration.providers import quickbooks_token_coord as tc

NOW = 1_800_000_000.0


class FakeIntuit:
    """The token endpoint: every refresh rotates the refresh token; ``grace`` models whether the previous token still works once."""

    def __init__(self, *, grace: bool = True, delay: float = 0.0):
        self.mu = threading.Lock()
        self.n, self.current, self.previous, self.grace, self.delay = 0, "RT-0", None, grace, delay
        self.calls = 0

    def post(self, url, headers, body):
        rt = dict(urllib.parse.parse_qsl(body.decode()))["refresh_token"]
        assert headers["Authorization"].startswith("Basic ")
        time.sleep(self.delay)
        with self.mu:
            self.calls += 1
            if rt != self.current and not (self.grace and rt == self.previous):
                return 400, {"error": "invalid_grant"}
            self.n += 1
            self.previous, self.current = self.current, f"RT-{self.n}"
            return 200, {"access_token": f"AT-{self.n}", "refresh_token": self.current, "expires_in": 3600,
                         "x_refresh_token_expires_in": 8640000}


def _record(**kw):
    rec = {"access_token": "AT-old", "refresh_token": "RT-0", "expires_at": NOW - 10, "realm_id": "9341450000000001"}
    rec.update(kw)
    return rec


def _manager(store, intuit, **kw):
    return tc.build_token_manager(client_id="cid", client_secret=lambda: "csecret", store=store, post_form=intuit.post,
                                  bootstrap_refresh_token=lambda: "", clock=lambda: NOW, **kw)


def _seed(path, **kw):
    core.FileTokenStore(path).save(_record(**kw))


def _run_threads(fns):
    out, errs = [None] * len(fns), [None] * len(fns)

    def wrap(i, fn):
        try:
            out[i] = fn()
        except BaseException as e:      # noqa: BLE001
            errs[i] = e
    ts = [threading.Thread(target=wrap, args=(i, f)) for i, f in enumerate(fns)]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    return out, errs


# ── why this exists: the pinned manager alone loses a race between two processes ───────────────────────
def test_without_coordination_two_refreshers_sharing_one_file_break_each_other(tmp_path):
    path = str(tmp_path / "t.json")
    _seed(path)
    intuit = FakeIntuit(grace=False, delay=0.3)
    mgrs = [core.QuickBooksTokenManager(client_id="c", client_secret=lambda: "s", store=core.FileTokenStore(path), post_form=intuit.post,
                                        clock=lambda: NOW) for _ in range(2)]
    out, errs = _run_threads([m.access_token for m in mgrs])
    assert any(e is not None for e in errs), "one refresher used a rotated-away token"


# ── local store: lock + CAS ──────────────────────────────────────────────────────────────────────────────
def test_two_concurrent_refreshers_refresh_once_and_both_get_a_valid_token(tmp_path):
    path = str(tmp_path / "cfg" / "t.json")
    _seed(path)
    intuit = FakeIntuit(grace=False, delay=0.2)
    mgrs = [_manager(tc.SequencedFileStore(path), intuit) for _ in range(2)]
    out, errs = _run_threads([m.access_token for m in mgrs])
    assert errs == [None, None] and out[0] == out[1] == "AT-1"
    assert intuit.calls == 1, "the second refresher adopted the first one's token instead of refreshing again"
    assert sum(m.adopted for m in mgrs) == 1
    rec = core.FileTokenStore(path).load()
    assert rec["refresh_token"] == "RT-1" and rec["previous_refresh_token"] == "RT-0" and rec["seq"] == 1


def test_many_refreshers_on_one_store_do_one_rotation(tmp_path):
    path = str(tmp_path / "t.json")
    _seed(path)
    intuit = FakeIntuit(grace=False, delay=0.05)
    mgrs = [_manager(tc.SequencedFileStore(path), intuit) for _ in range(6)]
    out, errs = _run_threads([m.access_token for m in mgrs])
    assert errs == [None] * 6 and set(out) == {"AT-1"} and intuit.calls == 1


def test_a_save_based_on_a_stale_record_never_overwrites_a_newer_one(tmp_path):
    path = str(tmp_path / "t.json")
    _seed(path)
    a, b = tc.SequencedFileStore(path), tc.SequencedFileStore(path)
    ra, rb = a.load(), b.load()
    b.save({**rb, "refresh_token": "RT-NEWER", "access_token": "AT-NEWER"})
    with pytest.raises(tc.StaleTokenRecord):
        a.save({**ra, "refresh_token": "RT-OLDER"})
    assert core.FileTokenStore(path).load()["refresh_token"] == "RT-NEWER"


def test_token_file_stays_owner_only_and_nothing_secret_is_in_errors(tmp_path):
    path = str(tmp_path / "cfg" / "t.json")
    _seed(path, refresh_token="RT-SECRETVALUE")
    st = tc.SequencedFileStore(path)
    st.save({**st.load(), "access_token": "AT-x"})
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    m = _manager(tc.SequencedFileStore(path), FakeIntuit(grace=False))      # the fake only knows RT-0: invalid_grant
    with pytest.raises(core.QboError) as e:
        m.access_token()
    assert "RT-SECRETVALUE" not in str(e.value) and e.value.code == "auth_revoked"


# ── crash between Intuit's answer and the store write ────────────────────────────────────────────────────
class Crash(BaseException):
    """The process dies (not an Exception: nothing in the manager gets to handle it)."""


class CrashingStore(tc.SequencedFileStore):
    armed = True

    def save(self, record):
        if self.armed:
            raise Crash()
        super().save(record)


@pytest.mark.parametrize("grace", [True, False])
def test_a_crash_before_the_store_write_leaves_the_previous_record_intact_and_never_corrupts_it(tmp_path, grace):
    path = str(tmp_path / "t.json")
    _seed(path)
    intuit = FakeIntuit(grace=grace)
    with pytest.raises(Crash):
        _manager(CrashingStore(path), intuit).access_token()
    before = core.FileTokenStore(path).load()
    assert before["refresh_token"] == "RT-0" and "seq" not in before, "the old record is untouched (atomic replace)"
    assert intuit.calls == 1 and intuit.current == "RT-1"
    # a new process starts
    m2 = _manager(tc.SequencedFileStore(path), intuit)
    if grace:
        assert m2.access_token() == "AT-2"                   # the previous token was still honoured: nothing lost
        assert core.FileTokenStore(path).load()["refresh_token"] == "RT-2"
    else:
        with pytest.raises(core.QboError) as e:              # unrecoverable, and loud: re-run the connect step
            m2.access_token()
        assert e.value.code == "auth_revoked" and "connect" in str(e.value)
        assert core.FileTokenStore(path).load()["refresh_token"] == "RT-0"


def test_a_failed_save_keeps_the_rotated_token_in_a_recovery_file_and_the_next_process_stores_it_first(tmp_path):
    path = str(tmp_path / "t.json")
    _seed(path)
    intuit = FakeIntuit(grace=False)

    class Failing(tc.SequencedFileStore):
        def save(self, record):
            raise OSError("disk full")
    m1 = _manager(Failing(path), intuit)
    with pytest.raises(core.QboError) as e:
        m1.access_token()
    assert "RT-1" not in str(e.value)
    rec_path = path + ".pending"
    assert stat.S_IMODE(os.stat(rec_path).st_mode) == 0o600 and json.load(open(rec_path))["refresh_token"] == "RT-1"
    assert core.FileTokenStore(path).load()["refresh_token"] == "RT-0"
    # the next process: flushes the recovery record, does NOT call Intuit again (RT-0 is dead), and uses it
    m2 = _manager(tc.SequencedFileStore(path), intuit)
    m2.access_token()
    assert intuit.calls == 1
    assert core.FileTokenStore(path).load()["refresh_token"] == "RT-1" and not os.path.exists(rec_path)


def test_a_recovery_record_older_than_the_stored_one_is_dropped_not_written_over_it(tmp_path):
    path = str(tmp_path / "t.json")
    _seed(path)
    s = tc.SequencedFileStore(path)
    s.save({**s.load(), "refresh_token": "RT-NEWEST", "access_token": "AT-NEWEST", "expires_at": NOW + 3000})
    with open(path + ".pending", "w") as fh:
        json.dump(_record(refresh_token="RT-STALE", seq=0), fh)
    m = _manager(tc.SequencedFileStore(path), FakeIntuit())
    assert m.access_token() == "AT-NEWEST"
    assert core.FileTokenStore(path).load()["refresh_token"] == "RT-NEWEST" and m.superseded == 1


# ── Vault KV v2 ──────────────────────────────────────────────────────────────────────────────────────────
class FakeVault:
    """KV v2 semantics for one secret: GET data, PATCH (merge, options.cas), no other write. Records every call."""

    def __init__(self, data=None, *, deny=None):
        self.mu = threading.Lock()
        self.data = dict(data or {})
        self.version = 1 if data else 0
        self.calls, self.deny = [], deny or ()

    def http(self, method, url, headers, body):
        assert headers["X-Vault-Token"]
        with self.mu:
            self.calls.append(method)
            if method in self.deny:
                return 403, {"errors": ["permission denied"]}
            if method == "GET":
                if not self.version:
                    return 404, {}
                return 200, {"data": {"data": dict(self.data), "metadata": {"version": self.version}}}
            assert method == "PATCH" and headers["Content-Type"] == "application/merge-patch+json", "never a whole-secret replace"
            req = json.loads(body)
            if req["options"]["cas"] != self.version:
                return 400, {"errors": ["check-and-set parameter did not match the current version"]}
            self.data.update(req["data"])
            self.version += 1
            return 200, {"data": {"version": self.version}}


def _vault(fv, **kw):
    return tc.VaultTokenStore("http://vault.test", "s.FIXTURETOKEN", http=fv.http, sleep=lambda s: time.sleep(0.01), **kw)


CLIENT = {"INTUIT_CLIENT_ID": "id-fixture", "INTUIT_CLIENT_SECRET": "secret-fixture"}


def test_vault_save_patches_only_its_own_key_and_preserves_the_client_pair():
    fv = FakeVault(CLIENT)
    v = _vault(fv)
    assert v.load() is None
    v.save(_record())
    assert fv.data["INTUIT_CLIENT_ID"] == "id-fixture" and fv.data["INTUIT_CLIENT_SECRET"] == "secret-fixture"
    assert json.loads(fv.data[tc.VAULT_KEY_RECORD])["refresh_token"] == "RT-0"
    assert set(fv.calls) <= {"GET", "PATCH"}, "no PUT/POST/DELETE: no whole-secret replace"
    assert v.load()["refresh_token"] == "RT-0"


def test_vault_cas_rejects_a_stale_writer():
    fv = FakeVault(CLIENT)
    a, b = _vault(fv), _vault(fv)
    a.load(), b.load()
    a.save(_record(refresh_token="RT-A"))
    with pytest.raises(tc.StaleTokenRecord):
        b.save(_record(refresh_token="RT-B"))
    assert json.loads(fv.data[tc.VAULT_KEY_RECORD])["refresh_token"] == "RT-A"


def test_two_concurrent_refreshers_through_vault_refresh_once():
    fv = FakeVault({**CLIENT, tc.VAULT_KEY_RECORD: json.dumps(_record())})
    intuit = FakeIntuit(grace=False, delay=0.2)
    mgrs = [_manager(_vault(fv), intuit, recovery_path="") for _ in range(2)]
    out, errs = _run_threads([m.access_token for m in mgrs])
    assert errs == [None, None] and out[0] == out[1] == "AT-1" and intuit.calls == 1
    rec = json.loads(fv.data[tc.VAULT_KEY_RECORD])
    assert rec["refresh_token"] == "RT-1" and rec["previous_refresh_token"] == "RT-0"
    assert fv.data[tc.VAULT_KEY_LEASE] == "" and fv.data["INTUIT_CLIENT_SECRET"] == "secret-fixture"


def test_vault_without_patch_rights_fails_loudly_names_no_token_and_the_local_file_still_works(tmp_path):
    fv = FakeVault({**CLIENT, tc.VAULT_KEY_RECORD: json.dumps(_record())}, deny=("PATCH",))
    v = _vault(fv)
    v.load()
    with pytest.raises(OSError) as e:
        v.save(_record(refresh_token="RT-9"))
    assert "403" in str(e.value) and "patch" in str(e.value) and "FIXTURETOKEN" not in str(e.value) and "RT-9" not in str(e.value)
    path = str(tmp_path / "t.json")                         # meanwhile the local 0600 file keeps working
    _seed(path)
    assert _manager(tc.SequencedFileStore(path), FakeIntuit()).access_token() == "AT-1"


def test_migration_reads_back_before_the_local_copy_may_be_removed(tmp_path):
    path = str(tmp_path / "t.json")
    _seed(path, refresh_token="RT-LOCAL")
    fv = FakeVault(CLIENT)
    keep = tc.migrate_local_to_vault(path, _vault(fv))
    assert keep["migrated"] and keep["readback_matches"] and not keep["local_removed"] and os.path.exists(path)
    assert "RT-LOCAL" not in json.dumps(keep) and "realm_id" not in json.loads(fv.data[tc.VAULT_KEY_RECORD]), "realm id stays config"
    gone = tc.migrate_local_to_vault(path, _vault(fv), remove_local=True)
    assert gone["local_removed"] and not os.path.exists(path)
    assert fv.data["INTUIT_CLIENT_ID"] == "id-fixture"


def test_migration_never_overwrites_a_newer_vault_record_with_the_older_local_one(tmp_path):
    path = str(tmp_path / "t.json")
    _seed(path, refresh_token="RT-LOCAL")
    fv = FakeVault(CLIENT)
    tc.migrate_local_to_vault(path, _vault(fv))
    rec = json.loads(fv.data[tc.VAULT_KEY_RECORD])                # Vault later rotated past the local copy
    rec.update(refresh_token="RT-NEWER", previous_refresh_token="RT-LOCAL", access_token="AT-NEWER")
    fv.data[tc.VAULT_KEY_RECORD] = json.dumps(rec)
    fv.version += 1
    out = tc.migrate_local_to_vault(path, _vault(fv), remove_local=True)
    assert out["migrated"] and out["vault_already_current"] and not out["wrote_to_vault"] and out["local_removed"]
    assert json.loads(fv.data[tc.VAULT_KEY_RECORD])["refresh_token"] == "RT-NEWER"
    _seed(path, refresh_token="RT-STRANGER")                      # an unrelated lineage is never replaced, local stays
    other = tc.migrate_local_to_vault(path, _vault(fv), remove_local=True)
    assert other["migrated"] is False and not other["local_removed"] and os.path.exists(path)
    assert json.loads(fv.data[tc.VAULT_KEY_RECORD])["refresh_token"] == "RT-NEWER"


def test_migration_keeps_the_local_copy_when_the_read_back_differs(tmp_path):
    path = str(tmp_path / "t.json")
    _seed(path, refresh_token="RT-LOCAL")

    class Lossy(FakeVault):
        def http(self, method, url, headers, body):
            r = super().http(method, url, headers, body)
            if method == "GET" and self.version and tc.VAULT_KEY_RECORD in self.data:
                rec = json.loads(self.data[tc.VAULT_KEY_RECORD])
                rec["refresh_token"] = "RT-DIFFERENT"
                return 200, {"data": {"data": {**self.data, tc.VAULT_KEY_RECORD: json.dumps(rec)}, "metadata": {"version": self.version}}}
            return r
    out = tc.migrate_local_to_vault(path, _vault(Lossy(CLIENT)), remove_local=True)
    assert out["migrated"] is False and not out["local_removed"] and os.path.exists(path)


def test_the_store_choice_follows_the_environment(tmp_path):
    p = str(tmp_path / "x.json")
    assert isinstance(tc.store_from_env({}, p), tc.SequencedFileStore)
    v = tc.store_from_env({"QUICKBOOKS_TOKEN_STORE": "vault", "VAULT_ADDR": "http://v", "VAULT_TOKEN": "s.x"}, p)
    assert isinstance(v, tc.VaultTokenStore)


def test_cli_migrate_refuses_without_vault_credentials_and_reports_a_missing_capability_without_changing_anything(tmp_path):
    path = str(tmp_path / "t.json")
    _seed(path)
    out: list = []
    nokc = lambda a: ""      # noqa: E731
    assert tc.main(["migrate"], env={"QUICKBOOKS_TOKEN_STORE_PATH": path}, out=out.append, keychain=nokc) == 2 and os.path.exists(path)
    assert tc.main(["migrate"], env={"QUICKBOOKS_TOKEN_STORE_PATH": path, "VAULT_ADDR": "http://v"}, out=out.append, keychain=nokc) == 2
    fv = FakeVault(CLIENT, deny=("PATCH",))
    out = []
    code = tc.main(["migrate", "--remove-local"], env={"QUICKBOOKS_TOKEN_STORE_PATH": path, "VAULT_ADDR": "http://v", "VAULT_TOKEN": "s.FIX"},
                   out=out.append, http=fv.http)
    assert code == 1 and "patch" in "\n".join(out) and "s.FIX" not in "\n".join(out) and os.path.exists(path)
    ok = FakeVault(CLIENT)
    out = []
    assert tc.main(["migrate"], env={"QUICKBOOKS_TOKEN_STORE_PATH": path, "VAULT_ADDR": "http://v", "VAULT_TOKEN": "s.FIX"},
                   out=out.append, http=ok.http) == 0 and '"readback_matches": true' in out[0]


class FakeApproleVault(FakeVault):
    """FakeVault plus AppRole login with a short-lived token, sys/capabilities-self, and an ACL (read + patch on one path only)."""

    def __init__(self, data=None, *, role="role-1", sid="sid-1", ttl_calls=10_000):
        super().__init__(data)
        self.role, self.sid, self.logins, self.tokens, self.ttl_calls, self.used = role, sid, 0, {}, ttl_calls, 0

    def http(self, method, url, headers, body):
        if url.endswith("/v1/auth/approle/login"):
            req = json.loads(body)
            if (req["role_id"], req["secret_id"]) != (self.role, self.sid):
                return 400, {"errors": ["invalid role or secret ID"]}
            self.logins += 1
            tok = f"s.AR{self.logins}"
            self.tokens[tok] = 0
            return 200, {"auth": {"client_token": tok, "lease_duration": 900}}
        tok = headers.get("X-Vault-Token", "")
        if tok not in self.tokens or self.tokens[tok] >= self.ttl_calls:
            return 403, {"errors": ["permission denied"]}
        self.tokens[tok] += 1
        if url.endswith("/v1/sys/capabilities-self"):
            paths = json.loads(body)["paths"]
            return 200, {"data": {p: (["patch", "read"] if p == "vibexgen/data/intuit-test" else ["deny"]) for p in paths}}
        return super().http(method, url, headers, body)


def test_approle_identity_logs_in_relogs_after_token_expiry_and_never_leaks_the_secret_id():
    fv = FakeApproleVault({**CLIENT, tc.VAULT_KEY_RECORD: json.dumps(_record())}, ttl_calls=3)
    env = {"VAULT_ADDR": "http://v", "VAULT_ROLE_ID": "role-1", "VAULT_SECRET_ID": "sid-1", "QUICKBOOKS_TOKEN_STORE": "vault"}
    st = tc.vault_store_from_env(env, http=fv.http)
    for _ in range(4):                                          # more calls than one token lives for: it logs in again by itself
        assert st.load()["refresh_token"] == "RT-0"
    assert fv.logins >= 2
    with pytest.raises(OSError) as e:
        tc.vault_store_from_env({**env, "VAULT_SECRET_ID": "wrong-sid"}, http=fv.http)
    assert "wrong-sid" not in str(e.value) and "sid-1" not in str(e.value)


def test_approle_identity_credentials_may_come_from_the_keychain_and_check_reports_capabilities():
    fv = FakeApproleVault({**CLIENT})
    kc = {"role_id": "role-1", "secret_id": "sid-1"}.get
    out: list = []
    code = tc.main(["check"], env={"VAULT_ADDR": "http://v"}, out=out.append, http=fv.http, keychain=lambda a: kc(a, ""))
    rep = json.loads(out[0])
    assert code == 0 and rep["capabilities"] == ["patch", "read"] and rep["has_read_and_patch"] and not rep["can_replace_or_delete"]
    assert rep["other_path_capabilities"] == ["deny"] and "sid-1" not in out[0] and "s.AR" not in out[0]


# ── Vault as the configured default store (the non-secret connection config), no local token file ─────────────────
def _config(path, **extra):
    from agentic_os.integration.providers import quickbooks_seed as qs
    qs.write_connection_config(path, realm_id="9341450000000001", company="Sandbox", accounts={"QUICKBOOKS_ACCOUNT_BANK": "35"}, created=[])
    rec = json.loads(open(path).read())
    rec.update(extra)
    open(path, "w").write(json.dumps(rec))


def test_the_connection_config_selects_vault_and_the_environment_still_wins(tmp_path):
    from agentic_os.integration.providers import quickbooks_seed as qs
    cfg = str(tmp_path / "config.json")
    _config(cfg, token_store="vault", vault_addr="http://127.0.0.1:8200", vault_path="vibexgen/intuit-test")
    env = qs.with_connection_config({"QUICKBOOKS_CONFIG_PATH": cfg, "QUICKBOOKS_TOKEN_STORE_PATH": str(tmp_path / "none.json")})
    assert env["QUICKBOOKS_TOKEN_STORE"] == "vault" and env["VAULT_ADDR"] == "http://127.0.0.1:8200"
    assert env["QUICKBOOKS_VAULT_PATH"] == "vibexgen/intuit-test" and env["QUICKBOOKS_REALM_ID"] == "9341450000000001"
    over = qs.with_connection_config({"QUICKBOOKS_CONFIG_PATH": cfg, "QUICKBOOKS_TOKEN_STORE": "file", "VAULT_ADDR": "http://other:8200"})
    assert over["QUICKBOOKS_TOKEN_STORE"] == "file" and over["VAULT_ADDR"] == "http://other:8200"
    assert not {"refresh_token", "access_token", "secret"} & set(json.load(open(cfg)))                       # nothing secret in the file
    qs.write_connection_config(cfg, realm_id="9341450000000001", company="Sandbox", accounts={}, created=[])   # a reconnect keeps the choice
    assert json.load(open(cfg))["token_store"] == "vault"


def test_the_sandbox_adapter_works_without_a_local_token_file_by_using_the_configured_vault_store(tmp_path, monkeypatch):
    from agentic_os.integrations import quickbooks_connect as qcn
    cfg = str(tmp_path / "config.json")
    _config(cfg, token_store="vault", vault_addr="http://127.0.0.1:8200")
    seen = {}
    fv = FakeVault({**CLIENT, tc.VAULT_KEY_RECORD: json.dumps({k: v for k, v in _record(expires_at=NOW + 3000).items() if k != "realm_id"})})

    def fake_store(env, default):
        seen.update(env)
        return _vault(fv)
    monkeypatch.setattr(tc, "store_from_env", fake_store)
    sb = qcn._Sandbox({"QUICKBOOKS_CONFIG_PATH": cfg, "QUICKBOOKS_TOKEN_STORE_PATH": str(tmp_path / "gone.json"),
                       "QUICKBOOKS_CLIENT_ID": "cid", "QUICKBOOKS_CLIENT_SECRET": "csecret"}, None, lambda: NOW)
    cl = sb.client()
    assert seen["QUICKBOOKS_TOKEN_STORE"] == "vault" and cl.realm_id == "9341450000000001"
    assert cl._tokens._recovery.endswith(".pending") and not os.path.exists(str(tmp_path / "gone.json"))
