"""The Stripe test-mode replay gate (tests/live/stripe_replay_gate.py) run end to end against the fake Stripe on loopback
(tests/_loopback_stripe.py), through the real hardened connectors ``StripeAdapter`` and ``UrllibTransport``. No real key, no network
beyond 127.0.0.1. Keys here are generated per test and never written in this file.

What is proved: the gate passes against a provider that replays same-key requests and fails against one that does not; it refuses
anything but a test-mode key before any request; the key never appears in its console output or report, also when the provider echoes
it in error messages or an exception carries it; and when redaction fails, the self-check withholds the output and writes nothing."""
from __future__ import annotations

import json
import os
import secrets

import pytest

pytest.importorskip("redevops_connectors.providers.stripe_refund_pins",
                    reason="needs a redevops-connectors release containing the Stripe refund hardening (#32, 5d1a411)")

from tests._loopback_stripe import LoopbackStripe, LoopbackTransport  # noqa: E402
from tests.live import stripe_replay_gate as G  # noqa: E402


def _key(kind: str = "sk", mode: str = "test") -> str:
    return f"{kind}_{mode}_" + "Gate" + secrets.token_hex(12)


def _files(root) -> dict:
    out = {}
    for d, _, names in os.walk(root):
        for n in names:
            p = os.path.join(d, n)
            with open(p, encoding="utf-8") as fh:
                out[p] = fh.read()
    return out


def _run(tmp_path, capsys, key, setup=None, transport=None):
    with LoopbackStripe() as s:
        if setup:
            setup(s)
        code = G.run_gate({G.KEY_ENV: key}, out_root=str(tmp_path / "reports"), transport=transport or LoopbackTransport(s.port, timeout=5),
                          settle_s=0.0)
    cap = capsys.readouterr()
    return code, s.state, _files(tmp_path / "reports"), cap.out + cap.err


def _no_key_anywhere(key, files, console):
    for text in [console, *files.values()]:
        assert key not in text and not G._KEY_SCAN.search(text)
        assert key[-8:] not in text                                        # not even the tail


@pytest.mark.parametrize("kind", ["sk", "rk"])
def test_the_gate_passes_against_a_provider_that_replays(tmp_path, capsys, kind):
    key = _key(kind)
    code, st, files, console = _run(tmp_path, capsys, key)
    assert code == 0
    (folder,) = {os.path.dirname(p) for p in files}
    assert os.path.basename(folder).startswith("stripe_test_mode_") and sorted(os.path.basename(p) for p in files) == ["report.json", "summary.md"]
    assert oct(os.stat(folder).st_mode & 0o777) == "0o700"
    report = json.loads(files[os.path.join(folder, "report.json")])
    assert report["result"] == "pass" and [a["id"] for a in report["assertions"]] == ["A1", "A2", "A3", "A4"]
    assert all(a["passed"] for a in report["assertions"])
    assert report["key_kind"] == ("restricted" if kind == "rk" else "secret")
    # only the gate's own objects: one payment, two refunds of it, nothing deleted or cancelled
    assert len(st.payment_intents) == 2 and len(st.refunds) == 2                      # the fake's fixture payment plus the gate's one
    assert {r["charge"] for r in st.refunds} == {report["objects_created"]["charge"]}
    assert {(r["method"], r["path"]) for r in st.requests if r["method"] != "GET"} == {("POST", "/v1/payment_intents"), ("POST", "/v1/refunds")}
    a1 = report["assertions"][0]["evidence"]
    assert a1["replayed_refund"] == a1["first_refund"] and a1["idempotent_replayed_header"] is True
    assert report["assertions"][2]["evidence"]["retry_idempotent_replayed_header"] is True
    _no_key_anywhere(key, files, console)


def test_the_gate_fails_against_a_provider_that_does_not_replay(tmp_path, capsys):
    key = _key()

    def forgetful(s):
        s.state.on_post = lambda path: s.state.forget_keys()               # every POST is new to it: a replay makes a second refund
    code, st, files, console = _run(tmp_path, capsys, key, forgetful)
    assert code == 1
    report = json.loads(next(v for p, v in files.items() if p.endswith("report.json")))
    failed = {a["id"] for a in report["assertions"] if not a["passed"]}
    assert report["result"] == "fail" and {"A1", "A3", "A4"} <= failed
    _no_key_anywhere(key, files, console)


#: low-entropy fakes, built at run time
_SK, _RK, _LIVE_SK, _LIVE_RK = "sk_" + "test_", "rk_" + "test_", "sk_" + "live_", "rk_" + "live_"
_BASE = _SK + "LowEntropyFake" + "0" * 16


@pytest.mark.parametrize("value", [
    "", lambda: _key("sk", "live"), lambda: _key("rk", "live"), lambda: _key("pk", "test"), lambda: " " + _key(), lambda: _key().upper(),
    lambda: "whsec_" + secrets.token_hex(12), lambda: _key()[:8], lambda: _key() + "\n",
    # a test-mode prefix in front of (or around) live key material
    lambda: _SK + _LIVE_SK + "0" * 24, lambda: _RK + _LIVE_RK + "0" * 24, lambda: _BASE + _LIVE_SK + "1" * 24, lambda: _BASE + "_live_" + "2" * 8,
    # characters outside ASCII letters and digits
    lambda: _BASE + '"', lambda: _BASE + "'", lambda: _SK + "LowEntropyFak\u00e9" + "0" * 16, lambda: _SK + "\uff2cowEntropyFake" + "0" * 16,
    lambda: _BASE + "-0", lambda: _BASE + "/0",
    # padding
    lambda: " " + _BASE, lambda: _BASE + " ", lambda: _BASE + "\t", lambda: "\t" + _BASE, lambda: _BASE + "\n", lambda: _BASE + "\r\n",
    lambda: _BASE + "\u00a0", lambda: "\u00a0" + _BASE, lambda: _BASE + "\u200b", lambda: "\u200b" + _BASE,
    # other kinds, too short
    lambda: "pk_" + "test_" + "LowEntropyFake" + "0" * 16, lambda: _SK + "0" * 15, lambda: _RK,
])
def test_anything_but_a_test_mode_key_is_refused_before_any_request(tmp_path, capsys, value):
    key = value() if callable(value) else value
    code, st, files, console = _run(tmp_path, capsys, key)
    assert code == 2 and st.requests == [] and files == {} and not (tmp_path / "reports").exists()
    assert "refused" in console
    if key.strip():
        assert key.strip() not in console
        assert len(key.strip()) <= 8 or key.strip()[8:] not in console


def test_a_low_entropy_test_mode_key_is_accepted():
    assert G.key_is_test_mode(_BASE) and G.key_is_test_mode(_RK + "LowEntropyFake" + "0" * 16) and G.key_is_test_mode(_SK + "0" * 16)


def test_a_missing_key_is_refused(tmp_path, capsys):
    assert G.run_gate({}, out_root=str(tmp_path)) == 2 and os.listdir(tmp_path) == []
    assert "not set" in capsys.readouterr().out


def test_the_key_is_redacted_when_the_provider_echoes_it_in_errors(tmp_path, capsys):
    key = _key()

    def leaky(s):
        s.state.leak_auth_in_errors = True                                 # every error message repeats the Authorization header
    code, st, files, console = _run(tmp_path, capsys, key, leaky)
    assert code == 0
    assert any("Bearer " + key in (r.get("headers") or {}).get("Authorization", "") for r in st.requests)
    report = next(v for p, v in files.items() if p.endswith("report.json"))
    assert G.REDACTED in json.loads(report)["assertions"][1]["evidence"]["raw_stripe_message"]    # an error path, redacted
    _no_key_anywhere(key, files, console)


def test_an_exception_carrying_the_key_is_redacted(tmp_path, capsys):
    key = _key()

    class Exploding:
        def request(self, method, url, *, headers=None, body=None, timeout=30.0):
            raise RuntimeError(f"connection failed with {headers.get('Authorization')} for a masked {key[:8]}****{key[-4:]}")
    code, st, files, console = _run(tmp_path, capsys, key, transport=Exploding())
    assert code == 1
    report = json.loads(next(v for p, v in files.items() if p.endswith("report.json")))
    assert report["result"] == "error" and G.REDACTED in report["error"] and "RuntimeError" in report["error"]
    _no_key_anywhere(key, files, console)


def test_the_self_check_fails_closed_when_redaction_fails(tmp_path, capsys, monkeypatch):
    key = _key()
    monkeypatch.setattr(G, "redact", lambda text, key: text)               # a broken redaction step

    class Exploding:
        def request(self, method, url, *, headers=None, body=None, timeout=30.0):
            raise RuntimeError(f"connection failed with {headers.get('Authorization')}")
    code, st, files, console = _run(tmp_path, capsys, key, transport=Exploding())
    assert code == 3 and files == {} and os.listdir(tmp_path / "reports") == []            # the empty run folder is removed too
    assert "redaction self-check failed" in console and "withheld" in console
    assert key not in console and not G._KEY_SCAN.search(console)


def test_a_report_that_would_carry_a_key_pattern_is_not_written(tmp_path, capsys, monkeypatch):
    key = _key()
    other = _key("rk", "live")                                             # not the gate's key: the pattern alone must stop the write
    real = G._summary
    monkeypatch.setattr(G, "_summary", lambda report: real(report) + other)
    code, st, files, console = _run(tmp_path, capsys, key)
    assert code == 3 and files == {} and os.listdir(tmp_path / "reports") == [] and other not in console and key not in console


def test_redact_and_leaks():
    key = _key()
    text = f"a {key} b sk_live_****abcd c rk_test_ d pk_test_x e"
    red = G.redact(text, key)
    assert key not in red and not G.leaks(red, key) and red.count(G.REDACTED) == 4
    assert G.leaks(key, key) and G.leaks("sk_live_", "") and not G.leaks("task_test_runner", "")
    assert G.key_is_test_mode(key) and G.key_is_test_mode(_key("rk")) and not G.key_is_test_mode(_key("sk", "live"))


# ── the report folder is made and checked before the first request ─────────────────────────────────────────────────────────────────
def test_an_out_path_that_is_a_file_is_refused_before_any_request(tmp_path, capsys):
    (tmp_path / "reports").write_text("not a directory")
    with LoopbackStripe() as s:
        code = G.run_gate({G.KEY_ENV: _BASE}, out_root=str(tmp_path / "reports"), transport=LoopbackTransport(s.port, timeout=5), settle_s=0.0)
    assert code == 2 and s.state.requests == [] and "refused" in capsys.readouterr().out


def test_an_unwritable_out_directory_is_refused_before_any_request(tmp_path, capsys):
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root writes anywhere")
    out = tmp_path / "reports"
    out.mkdir()
    out.chmod(0o500)
    try:
        with LoopbackStripe() as s:
            code = G.run_gate({G.KEY_ENV: _BASE}, out_root=str(out), transport=LoopbackTransport(s.port, timeout=5), settle_s=0.0)
    finally:
        out.chmod(0o700)
    assert code == 2 and s.state.requests == [] and os.listdir(out) == []
    assert "not a writable directory" in capsys.readouterr().out


def test_an_existing_report_folder_is_refused_before_any_request(tmp_path, capsys, monkeypatch):
    import datetime as real
    fixed = real.datetime(2026, 1, 2, 3, 4, 5, tzinfo=real.timezone.utc)

    class Clock(real.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed
    monkeypatch.setattr(G._dt, "datetime", Clock)
    out = tmp_path / "reports"
    (out / "stripe_test_mode_20260102T030405Z").mkdir(parents=True)        # another run in the same second
    with LoopbackStripe() as s:
        code = G.run_gate({G.KEY_ENV: _BASE}, out_root=str(out), transport=LoopbackTransport(s.port, timeout=5), settle_s=0.0)
    assert code == 2 and s.state.requests == [] and "already exists" in capsys.readouterr().out
    assert os.listdir(out / "stripe_test_mode_20260102T030405Z") == []


def test_the_loopback_mode_runs_the_whole_gate_without_reading_a_key(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(G.KEY_ENV, "not-a-key")                             # ignored by --loopback
    assert G.main(["--loopback", "--out", str(tmp_path)]) == 0
    (folder,) = os.listdir(tmp_path)
    assert folder.startswith("stripe_loopback_")
    report = json.loads((tmp_path / folder / "report.json").read_text())
    assert report["result"] == "pass" and all(a["passed"] for a in report["assertions"])
    assert "PASS" in capsys.readouterr().out


# ── the opt-in pytest wrapper never prints the key or the environment ───────────────────────────────────────────────────────────────
def test_a_failing_live_run_under_vv_prints_no_key_and_no_other_variable(tmp_path):
    import subprocess
    import sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    key = _BASE
    canary = "canary-" + "x" * 24
    home = tmp_path / "home"
    home.mkdir()
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "REDEVOPS_ALLOW_LIVE_TESTS": "1", G.KEY_ENV: key,
           "STRIPE_GATE_OUT_DIR": str(tmp_path / "out"), "GATE_CANARY_TOKEN": canary}
    r = subprocess.run([sys.executable, "-m", "pytest", "-vv", "-p", "no:cacheprovider", "-p", "tests._gate_no_network",
                        "tests/live/test_stripe_test_mode_replay.py"], cwd=root, env=env, capture_output=True, text=True, timeout=300)
    text = r.stdout + r.stderr
    assert r.returncode == 1 and "1 failed" in text and "the gate exited 1" in text, text[-2000:]
    assert key not in text and key[8:] not in text and canary not in text and "environ(" not in text


# ── a Stripe error answer is reported with its details, never with the key ─────────────────────────────────────────────────────────
def test_a_stripe_400_is_reported_with_its_details_and_no_key(tmp_path, capsys):
    key = _key()
    masked = "sk_" + "test_" + "****" + key[-4:]                       # how Stripe masks a key in its messages

    def failing(s):
        s.state.forced["POST /v1/payment_intents"] = (
            400, {"error": {"type": "invalid_request_error", "code": "payment_method_types_no_longer_supported", "param": "payment_method_types",
                            "doc_url": "https://stripe.com/docs/error-codes/payment-method-types-no-longer-supported",
                            "message": f"Invalid request with key {masked}; the key sent was {key}"}},
            {"Request-Id": "req_GATE0001", "Stripe-Version": "2025-03-31.basil"})
    code, st, files, console = _run(tmp_path, capsys, key, failing)
    assert code == 1 and len(st.requests) == 1                             # nothing was created
    report = json.loads(next(v for p, v in files.items() if p.endswith("report.json")))
    assert report["result"] == "error" and "payment_method_types_no_longer_supported" in report["error"] and "payment_method_types" in report["error"]
    (err,) = report["stripe_errors"]
    d = err["error_details"]
    assert err["path"] == "/v1/payment_intents" and err["status"] == 400
    assert (d["type"], d["code"], d["param"]) == ("invalid_request_error", "payment_method_types_no_longer_supported", "payment_method_types")
    assert d["doc_url"].endswith("payment-method-types-no-longer-supported") and d["message"].count(G.REDACTED) == 2
    assert err["response_request_id"] == "req_GATE0001" and err["response_stripe_version"] == "2025-03-31.basil"
    from redevops_connectors.providers.stripe import _version_header
    assert err["stripe_version_sent"] == _version_header().get("Stripe-Version", "(none: account default)")
    assert "type invalid_request_error, code payment_method_types_no_longer_supported, param payment_method_types" in console and "req_GATE0001" in console
    # the masked form is redacted too: the key-pattern scan flags any sk_test_ / rk_test_ text, so none may remain
    for text in [console, *files.values()]:
        assert "****" + key[-4:] not in text
    _no_key_anywhere(key, files, console)


def _sent_versions(st):
    return {next((v for k, v in r["headers"].items() if k.lower() == "stripe-version"), None) for r in st.requests}


def test_by_default_no_request_is_changed_and_the_gates_own_calls_send_the_connectors_pin(tmp_path, capsys):
    from redevops_connectors.providers.stripe import _version_header
    pin = _version_header().get("Stripe-Version")
    code, st, files, console = _run(tmp_path, capsys, _key())
    assert code == 0 and _sent_versions(st) == {pin, None}     # the adapter itself sends the pin on some requests only
    assert _sent_versions(type("S", (), {"requests": [r for r in st.requests if r["path"] == "/v1/payment_intents"]})) == {pin}
    report = json.loads(next(v for p, v in files.items() if p.endswith("report.json")))
    assert report["stripe_version"] == "connectors pin"


@pytest.mark.parametrize("choice, expected", [("account-default", {None}), ("2025-03-31.basil", {"2025-03-31.basil"})])
def test_the_stripe_version_option_applies_to_every_request(tmp_path, capsys, choice, expected):
    with LoopbackStripe() as s:
        code = G.run_gate({G.KEY_ENV: _key()}, out_root=str(tmp_path / "reports"), transport=LoopbackTransport(s.port, timeout=5),
                          settle_s=0.0, stripe_version=choice)
    assert code == 0 and _sent_versions(s.state) == expected
    report = json.loads(next(v for p, v in _files(tmp_path / "reports").items() if p.endswith("report.json")))
    assert report["stripe_version"] == ("none sent (account default)" if choice == "account-default" else choice)
    assert {e["stripe_version_sent"] for e in report["requests"]} == ({"(none: account default)"} if choice == "account-default" else {choice})


@pytest.mark.parametrize("bad", ["latest", "2025-03-31.Basil", "2025-03-31;x", ""])
def test_a_malformed_stripe_version_is_refused(bad, tmp_path, capsys):
    with pytest.raises(SystemExit) as e:
        G.main(["--loopback", "--stripe-version", bad, "--out", str(tmp_path)])
    assert e.value.code == 2 and os.listdir(tmp_path) == []


# ── the PaymentIntent create follows the current API (no payment_method_types) ──────────────────────────────────────────────────────
def test_the_gates_payment_request_never_names_payment_method_types(tmp_path, capsys):
    code, st, files, console = _run(tmp_path, capsys, _key())
    (pi,) = [r for r in st.requests if (r["method"], r["path"]) == ("POST", "/v1/payment_intents")]          # created exactly once
    assert code == 0 and not [k for k in pi["form"] if k.startswith("payment_method_types")]
    assert pi["form"]["automatic_payment_methods[enabled]"] == "true" and pi["form"]["automatic_payment_methods[allow_redirects]"] == "never"
    assert (pi["form"]["payment_method"], pi["form"]["confirm"], pi["form"]["amount"], pi["form"]["currency"]) == ("pm_card_visa", "true", "2000", "usd")
    assert "return_url" not in pi["form"]


def _pi_create(form):
    from tests._loopback_stripe import FakeStripeState
    st = FakeStripeState()
    base = {"amount": "2000", "currency": "usd", "payment_method": "pm_card_visa", "confirm": "true"}
    return st.handle("POST", "/v1/payment_intents", {}, {"Authorization": "Bearer " + _BASE}, dict(base, **form)), st


@pytest.mark.parametrize("old", [{"payment_method_types[]": "card"}, {"payment_method_types[0]": "card"}, {"payment_method_types": "card"},
                                 {"payment_method_types[]": "card", "automatic_payment_methods[allow_redirects]": "never"}])
def test_the_fake_refuses_a_payment_create_naming_payment_method_types(old):
    from tests._loopback_stripe import PAYMENT_METHOD_TYPES_REMOVED
    (status, body, *_), st = _pi_create(old)
    assert status == 400 and st.charges.keys() == {"ch_TEST123", "ch_OTHER456"}
    assert body["error"] == {"type": "invalid_request_error", "code": "payment_method_types_no_longer_supported",
                             "param": "payment_method_types", "message": PAYMENT_METHOD_TYPES_REMOVED}


def test_the_fake_needs_no_redirects_or_a_return_url_for_a_confirmed_payment():
    (status, body, *_), _ = _pi_create({})
    assert status == 400 and body["error"]["param"] == "return_url"
    (status, body, *_), _ = _pi_create({"automatic_payment_methods[enabled]": "true", "automatic_payment_methods[allow_redirects]": "always"})
    assert status == 400 and body["error"]["param"] == "return_url"
    assert _pi_create({"automatic_payment_methods[enabled]": "true", "automatic_payment_methods[allow_redirects]": "never"})[0][0] == 200
    assert _pi_create({"return_url": "https://example.invalid/done"})[0][0] == 200
