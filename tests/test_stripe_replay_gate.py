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


@pytest.mark.parametrize("value", [
    "", lambda: _key("sk", "live"), lambda: _key("rk", "live"), lambda: _key("pk", "test"), lambda: " " + _key(), lambda: _key().upper(),
    lambda: "whsec_" + secrets.token_hex(12), lambda: _key()[:8], lambda: _key() + "\n",
])
def test_anything_but_a_test_mode_key_is_refused_before_any_request(tmp_path, capsys, value):
    key = value() if callable(value) else value
    code, st, files, console = _run(tmp_path, capsys, key)
    assert code == 2 and st.requests == [] and files == {} and not (tmp_path / "reports").exists()
    assert "refused" in console
    if key.strip():
        assert key.strip() not in console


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
    assert code == 3 and files == {} and not (tmp_path / "reports").exists()
    assert "redaction self-check failed" in console and "withheld" in console
    assert key not in console and not G._KEY_SCAN.search(console)


def test_a_report_that_would_carry_a_key_pattern_is_not_written(tmp_path, capsys, monkeypatch):
    key = _key()
    other = _key("rk", "live")                                             # not the gate's key: the pattern alone must stop the write
    real = G._summary
    monkeypatch.setattr(G, "_summary", lambda report: real(report) + other)
    code, st, files, console = _run(tmp_path, capsys, key)
    assert code == 3 and files == {} and other not in console and key not in console


def test_redact_and_leaks():
    key = _key()
    text = f"a {key} b sk_live_****abcd c rk_test_ d pk_test_x e"
    red = G.redact(text, key)
    assert key not in red and not G.leaks(red, key) and red.count(G.REDACTED) == 4
    assert G.leaks(key, key) and G.leaks("sk_live_", "") and not G.leaks("task_test_runner", "")
    assert G.key_is_test_mode(key) and G.key_is_test_mode(_key("rk")) and not G.key_is_test_mode(_key("sk", "live"))
