"""Regression tests for the installed-facts driver (packaging/acceptance/installed_facts/facts_ui.mjs).

The stand-in runs start the driver against a stand-in "sidecar" and stand-in model endpoints; they need node and Playwright (PW_ROOT) and are
skipped without them. The static checks always run.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
D = ROOT / "packaging/acceptance/installed_facts"
SRC = (D / "facts_ui.mjs").read_text()


# ── static invariants ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_boot_errors_are_counted_from_the_first_load():
    body = SRC[SRC.index("const open = async (url) =>"):]
    body = body[:body.index("\n};")]
    assert body.index("svcDown = false") < body.index("p.goto(url)"), "errors of the first load must be counted"


def test_the_key_function_is_pinned_to_p5s_in_both_places():
    m = re.search(r"const KEY_FUNCTION = '([^']+)'", SRC)
    helper = subprocess.run([sys.executable, "-I", str(D / "key_helper.py"), "--name"], capture_output=True, text=True, check=True).stdout.strip()
    assert m and m.group(1) == helper == "context_runtime.contracts.relations:request_key"
    assert "spawnSync(process.env.AA_PYTHON" not in SRC and "['-I', path.join(HERE, 'key_helper.py'), indexFile]" in SRC


def test_the_key_helper_imports_nothing_it_is_told():
    src = (D / "key_helper.py").read_text()
    assert src.count("importlib.import_module(") == 1 and "importlib.import_module(KEY_FUNCTION[0])" in src
    assert 'idx.get("key_function") != ":".join(KEY_FUNCTION)' in src


def test_the_allow_list_needs_an_owner_and_the_exact_reason():
    assert "x.id && x.reason && x.owner" in SRC and "a.reason === r.detail" in SRC
    entries = json.loads((D / "qualify_allowlist.json").read_text())["unsupported"]
    assert entries[0] == {"id": "C-unauthorized-person", "reason": "desktop has a single person (local-owner); hosted-only check", "owner": "coordinator",
                          "covered_by": entries[0]["covered_by"]}
    assert "throw new Unsupported('desktop has a single person (local-owner); hosted-only check')" in SRC     # the exact recorded reason
    # the rows of the model-proposal and confirmation lifecycle: UNSUPPORTED only with the measured no-proposer reason, never a security row
    no_proposer = re.search(r"const NO_PROPOSER = '([^']+)'", SRC).group(1)
    rest = entries[1:]
    assert {e["id"] for e in rest} == {"R-gen-unread-unreachable", "R-gen-unread-propose", "V-proposal", "C-review", "C-stale", "C-confirm", "C-reject",
                                       "C-concurrent", "C-invalidate", "C-invalidate-consumers", "P-confirmations"}
    assert all(e["reason"] == no_proposer and e["owner"] == "coordinator (2026-12-08 ship directive)" and "covered_by" not in e for e in rest)
    assert not {e["id"] for e in entries} & {"C-unauthorized-anonymous", "C-unauthorized-csrf", "C-unauthorized-agent", "C-guard"}
    assert not any(e["id"].startswith("S-") or e["id"] == "P-aggregate" for e in entries)


def test_every_live_gate_row_is_an_inventory_row_and_exempt_rows_are_listed():
    rows = json.loads((D / "rows.json").read_text())
    assert set(rows["live_gate"]) <= set(rows["rows"]) and "K-consistency" in rows["live_gate"]
    assert set(rows["live_gate_exempt"]) <= set(rows["rows"]) and not set(rows["live_gate"]) & set(rows["live_gate_exempt"])
    assert {"C-unauthorized-anonymous", "C-invalidate-consumers", "P-confirmations", "C-guard"} <= set(rows["live_gate_exempt"])
    assert set(rows["host_gate_dependents"]) <= set(rows["live_gate_exempt"]) and {"C-invalidate-consumers", "P-confirmations"} <= set(rows["host_gate_dependents"])
    # the security rows and every S row run on every variant, in CI too: never host-gated
    gated = set(rows["live_gate"]) | set(rows["host_gate_dependents"])
    assert not gated & {"C-unauthorized-anonymous", "C-unauthorized-csrf", "C-unauthorized-agent", "C-guard"}
    assert not {r for r in gated if r.startswith("S-")} and {"S-gen-family", "S-gen-negative", "S-gen-update", "S-gen-scope-base", "S-all"} <= set(rows["rows"])
    assert "rows listed as making no model call made one" in SRC and "R-fault-control-production" in rows["rows"] and "P-aggregate" in rows["rows"]


def test_unauthorized_rows_claim_only_what_they_prove():
    body = SRC[SRC.index("await check('C-unauthorized-anonymous'"):SRC.index("await check('C-stale'")]
    assert "refusal(r) === 'auth_required'" in body and "refusal(r) === 'csrf_invalid'" in body
    agent = body[body.index("C-unauthorized-agent"):body.index("C-unauthorized-person")]
    assert "GATE_CODES.includes(refusal(r))" in agent and "/api/agent-gateway/capabilities" in agent and "same check as anonymous" in agent
    person = body[body.index("C-unauthorized-person"):]
    assert "throw new Unsupported(" in person and "PASS" not in person and "return" not in person.split("throw new Unsupported(")[0]


def test_the_real_routes_and_the_test_build_fault_control_are_used():
    for r in ("'/api/knowledge/fact-candidate'", "'/api/knowledge/fact-candidate/decision'", "'/api/knowledge/fact-confirmations'",
              "'/api/knowledge/answer-export'", "'/api/test/fact-faults'"):
        assert r in SRC
    assert "code === 'already_decided'" in SRC and "refusal(d) === 'stale'" in SRC
    fault = SRC[SRC.index("await check('R-fault-control-production'"):SRC.index("// ── P: restart")]
    assert "[404, 405].includes(r.status)" in fault and "pb !== fb" in fault and "AA_FACT_FAULT_ENV" not in SRC


def test_a_timed_out_row_closes_its_page_and_a_signal_still_writes_the_result():
    assert "rej(new Error(`over this row's time budget" in SRC and "await ctx.close()" in SRC[SRC.index("const check = async"):SRC.index("// ── session-wide")]
    assert "HARNESS-SIGNAL" in SRC and "finalize()" in SRC and "fs.rmSync(path.join(OUT, 'result.json')" in SRC


NODE = shutil.which("node")


def _lib(expr: str):
    js = f"import * as L from {json.dumps((D / 'lib.mjs').as_uri())}; import {{ createHash }} from 'node:crypto'; console.log(JSON.stringify({expr}));"
    return json.loads(subprocess.run([NODE, "--input-type=module", "-e", js], capture_output=True, text=True, check=True).stdout)


@pytest.mark.skipif(not NODE, reason="needs node")
def test_figures_are_whole_values_with_units():
    L18 = {"expect_kind": "answer", "figures": [{"value": "15", "unit": "days"}], "wrong_figures": ["60"]}
    L13 = {"expect_kind": "answer", "figures": [{"value": "36", "unit": "months"}], "wrong_figures": ["24", "12"]}
    o = lambda f, v: _lib(f"L.outcomeOf({json.dumps(f)}, {json.dumps(v)}).outcome")
    assert o(L18, {"late fee": {"status": "in_force", "value": "USD 1,500", "reasons": []}}) == "wrong"           # 1500 USD is not 15 days
    assert o(L13, {"term": {"status": "in_force", "value": "360 days", "reasons": []}}) == "wrong"                # no exact conversion to months
    assert o(L13, {"term": {"status": "in_force", "value": "36 months", "reasons": []}}) == "correct"
    assert o(L13, {"term": {"status": "in_force", "value": "12 months", "reasons": []}}) == "wrong"
    assert o(L13, {"term": {"status": "conflicted", "value": None, "reasons": []}}) == "withheld"
    assert o({"expect_kind": "abstain", "figures": []}, {"fee": {"status": "in_force", "value": "USD 7,200", "reasons": []}}) == "wrong"
    assert _lib('L.parseFig("USD 1,500")') == {"n": 1500, "unit": "USD"}


@pytest.mark.skipif(not NODE, reason="needs node")
def test_the_canonical_form_is_the_same_bytes_as_python_ensure_ascii():
    v = {"b": ["é", "x\u2028y", 1, True, None], "a": {"ö": "ü", "z": "plain"}}
    js = _lib(f"L.canon({json.dumps(v)})")
    assert js == json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


@pytest.mark.skipif(not NODE, reason="needs node")
def test_the_coverage_gate_needs_the_pinned_baseline_and_no_regression(tmp_path):
    base = json.dumps({"datasets": {"public": {"correct": 3}}, "heads": {"p5": "abc"}}).encode()
    sha = hashlib.sha256(base).hexdigest()
    per = {"public": {"correct": 3, "wrong": 0, "withheld": 2, "abstained": 1}}
    call = lambda per, b, pin, committed=None: _lib(f"L.coverageErrors(new Map(Object.entries({json.dumps(per)})), {('Buffer.from(' + json.dumps(b.decode()) + ')') if b else 'null'}, {json.dumps(pin)}, (x) => createHash('sha256').update(x).digest('hex'), {json.dumps(committed if committed is not None else pin)})")
    assert call(per, base, sha) == []
    assert call(per, None, sha) and call(per, base, "") and call(per, base, "0" * 64)                  # missing, unpinned, mismatched
    assert call({"public": {**per["public"], "correct": 2}}, base, sha) == ["public: 2 correct, below the baseline of 3"]
    assert call({"public": {**per["public"], "wrong": 1}}, base, sha) == ["public: 1 wrong"]
    assert call({"pack2": per["public"]}, base, sha) == ["public: named by the baseline but not measured in this run", "pack2: measured but has no baseline"]
    assert call(per, base, sha, "1" * 64) == ["the D-A4 baseline digest given to the run is not the committed one"]


def test_the_ci_steps_never_stop_the_job_and_the_last_step_is_the_gate():
    """The installed_facts steps never stop the job (continue-on-error), so every other step of the job keeps its own condition and runs as
    it did; in qualify the last step fails the job on the verdict. Only the steps this harness adds carry an `if:` of their own."""
    import yaml
    wf = (ROOT / ".github/workflows/desktop-candidate-acceptance.yml").read_text()
    steps = yaml.safe_load(wf)["jobs"]["candidate"]["steps"]
    by_id = {s.get("id"): s for s in steps if s.get("id")}
    assert by_id["installed-facts"]["continue-on-error"] is True and by_id["installed-facts-prepare"]["continue-on-error"] is True
    gate = [s for s in steps if str(s.get("name", "")).startswith("Contract figures - a qualify run that did not qualify")]
    assert len(gate) == 1 and gate[0]["if"] == "always() && inputs.installed_facts_mode == 'qualify'" and steps[-1] is gate[0]
    ours = {"installed-facts", "installed-facts-prepare"}
    for s in steps:
        if s.get("id") in ours or s is gate[0]:
            continue
        assert "installed_facts" not in str(s.get("if", "")), s.get("name")
    step = wf[wf.index("- name: Contract figures in the installed app (installed_facts)"):]
    assert "${{ inputs.installed_facts_mode }}" not in step[step.index("run: |"):step.index("run: |") + 1200]   # the mode reaches run: through env only
    assert '<= {"LIVE_GATE", "HOSTED_CHECKS"}' in wf and "grep -Eq '^[0-9a-f]{40}$'" in wf and "--fixtures-sha256" in wf and "--build-manifest" in wf


# ── stand-in runs ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
PW = os.environ.get("PW_ROOT", "")
needs_pw = pytest.mark.skipif(not (shutil.which("node") and PW and (Path(PW) / "node_modules" / "@playwright" / "test").is_dir()),
                              reason="needs node and Playwright under PW_ROOT")
FAKE_SIDECAR = textwrap.dedent("""\
    #!/usr/bin/env node
    import http from 'node:http';
    const port = Number(process.env.PROJECTS_PORT);
    const page = `<!doctype html><html><head><title>x</title></head><body><main><h1>App</h1>
    <aside aria-label="Sidekick"><input aria-label="Ask Sidekick"><div class="msg sk">.</div></aside>
    <script>console.error('BOOT-CONSOLE-ERROR'); fetch('/api/boot');</script></main></body></html>`;
    const srv = http.createServer((q, s) => { const j = (c, o) => { s.writeHead(c, {'content-type':'application/json'}); s.end(JSON.stringify(o)); };
      if (q.url === '/' || q.url.startsWith('/#')) { s.writeHead(200, {'content-type':'text/html'}); return s.end(page); }
      if (q.url === '/api/boot') return j(500, {error:'boot failed'});
      if (q.url === '/api/desktop') return j(200, {});
      return j(404, {detail: 'no'}); });
    srv.listen(port, '127.0.0.1', () => console.log(`open http://127.0.0.1:${port}/#lc=abcdef`));
    process.stdin.on('end', () => process.exit(0)); process.stdin.resume();
    """)


def _fixtures(tmp_path: Path) -> Path:
    fx = tmp_path / "fx"
    subprocess.run([sys.executable, "-I", str(D / "fixtures.py"), str(fx)], check=True, capture_output=True,
                   env={**os.environ, "AA_SEALED_ABSENT_OK": "1"})                     # the stand-in runs are not about the sealed set
    return fx


def _run(tmp_path: Path, env_extra: dict, args=()) -> dict:
    side = tmp_path / "fake_sidecar.mjs"
    side.write_text(FAKE_SIDECAR)
    side.chmod(0o755)
    out = tmp_path / ("out-" + hashlib.sha1(json.dumps([env_extra, list(args)]).encode()).hexdigest()[:8])
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "PW_ROOT": PW, "TMPDIR": str(tmp_path), **env_extra}
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        env["PLAYWRIGHT_BROWSERS_PATH"] = os.environ["PLAYWRIGHT_BROWSERS_PATH"]
    subprocess.run(["node", str(D / "facts_ui.mjs"), "--sidecar", str(side), "--fixtures", str(_fixtures(tmp_path)), "--out", str(out), *args],
                   env=env, capture_output=True, text=True, timeout=600)
    return json.loads((out / "result.json").read_text())


@needs_pw
def test_errors_of_the_first_load_are_recorded(tmp_path):
    r = _run(tmp_path, {})
    assert any("BOOT-CONSOLE-ERROR" in c for c in r["errors"]["console"]), r["errors"]
    assert any("/api/boot" in f for f in r["errors"]["failed"]), r["errors"]


class _Model(BaseHTTPRequestHandler):
    ids = ["qwen3-via-fallback-router"]

    def do_GET(self):
        self.send_response(200); self.send_header("content-type", "application/json"); self.end_headers()
        self.wfile.write(json.dumps({"data": [{"id": i} for i in self.ids]}).encode())

    def log_message(self, *a):
        pass


def _serve(port=0):
    s = HTTPServer(("127.0.0.1", port), _Model)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


@needs_pw
def test_live_mode_refuses_anything_but_the_approved_endpoint(tmp_path):
    s = _serve()
    port = s.server_address[1]
    try:
        r = _run(tmp_path, {"AA_MODEL": "live", "AA_MODEL_LIVE_URL": f"http://127.0.0.1:{port}/v1", "AA_MODEL_LIVE_ENDPOINT": "127.0.0.1:1"})
        assert r["results"][0]["id"] == "HARNESS" and "not the approved endpoint" in r["results"][0]["detail"]
        r = _run(tmp_path, {"AA_MODEL": "live", "AA_MODEL_LIVE_URL": "http://localhost:8000/v1", "AA_MODEL_LIVE_ENDPOINT": "localhost:8000"})
        assert "IP literal" in r["results"][0]["detail"]
    finally:
        s.shutdown()
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", 8010)) == 0:
            pytest.skip("something listens on 8010 here")
    r = _run(tmp_path, {"AA_MODEL": "live", "AA_MODEL_LIVE_URL": "http://127.0.0.1:8010/v1", "AA_MODEL_LIVE_ENDPOINT": "127.0.0.1:8010"})
    assert "falls back to Grok" in r["results"][0]["detail"]


def _replay_dir(tmp_path: Path, **over) -> Path:
    d = tmp_path / "replay"
    d.mkdir(exist_ok=True)
    (d / "r1.json").write_text(json.dumps({"content": "{}"}))
    recs = {"k1": {"file": "r1.json", "sha256": hashlib.sha256((d / "r1.json").read_bytes()).hexdigest()}}

    def canon(v):
        if isinstance(v, list):
            return "[" + ",".join(canon(x) for x in v) + "]"
        if isinstance(v, dict):
            return "{" + ",".join(json.dumps(k) + ":" + canon(v[k]) for k in sorted(v)) + "}"
        return json.dumps(v)
    idx = {"model": "Qwen/Qwen3.8-27B-FP8", "key_function": "context_runtime.contracts.relations:request_key", "source_run": "p5-eval-1",
           "model_root": "Qwen/Qwen3.8-27B-FP8", "artifact_digest": "sha256:aa", "model_revision": "r1", "records": recs}
    idx["manifest_sha256"] = hashlib.sha256(canon({k: idx[k] for k in ("model", "source_run", "model_root", "artifact_digest", "model_revision",
                                                                        "key_function", "records")}).encode()).hexdigest()
    idx.update(over)
    (d / "index.json").write_text(json.dumps(idx))
    return d


@needs_pw
@pytest.mark.parametrize("over,needle", [({"key_function": "os:system"}, "pinned function"), ({"model": "grok-4"}, "not recorded from the Qwen"),
                                         ({"manifest_sha256": "0" * 64}, "manifest digest"), ({"source_run": ""}, "names no source run")])
def test_a_replay_with_wrong_provenance_is_refused(tmp_path, over, needle):
    r = _run(tmp_path, {"AA_MODEL": "replay"}, ["--model-replay", str(_replay_dir(tmp_path, **over))])
    assert r["results"][0]["id"] == "HARNESS" and needle in r["results"][0]["detail"], r["results"][0]


def test_build_identity_is_computed_before_it_is_checked():
    fn = SRC[SRC.index("const describeBuild"):SRC.index("const killChild")]
    lines = fn.splitlines()
    sha_line = next(i for i, l in enumerate(lines) if "b.sha256 = sha256File(bin)" in l)
    pin_line = next(i for i, l in enumerate(lines) if "assert(b.sha256 === pinSha" in l)
    assert sha_line < pin_line and "//" not in lines[sha_line].split("b.sha256 = sha256File(bin)")[0]   # not inside a comment
    assert "const pinSha = (b.pinned || {}).sha256 || null;" in fn
    assert "assert(b.sha256 === pinSha || as," in fn and "b.pinned.shipped(b.sha256)" in fn


@pytest.mark.skipif(not NODE, reason="needs node")
def test_a_bundled_copy_of_the_sidecar_is_pinned_only_by_its_own_manifest_entry():
    """The AppImage bundler patches the sidecar it copies (native-packaging 48174946660: 4f778f14... in the AppDir, c0fc8d23... frozen); the
    manifest of the same build records that copy under launcher_bundles. Only those entries pin; any other digest is refused."""
    frozen, copy, other = "c" * 64, "4" * 64, "e" * 64
    m = {"artifacts": {"sidecar": {"sha256": frozen}, "launcher_bundles": {"sha256_by_file": {
        "appimage/Agentic Apps R0-prime.AppDir/usr/bin/redevops-sidecar": copy, "deb/x/data/usr/bin/redevops-sidecar": frozen,
        "appimage/Agentic Apps R0-prime.AppDir/usr/bin/agentic-r0prime": other, "appimage/x/usr/bin/redevops-sidecar.sig": other}}}}
    call = lambda sha, man=m: _lib(f"L.shippedSidecar({json.dumps(man)}, {json.dumps(sha)})")
    assert call(frozen) == "sidecar" and call(copy) == "launcher_bundles:appimage/Agentic Apps R0-prime.AppDir/usr/bin/redevops-sidecar"
    assert call(other) is None and call("") is None and call(None) is None and call("C" * 63) is None
    assert call(copy, {"artifacts": {"sidecar": {"sha256": frozen}}}) is None and call(frozen, {}) is None


# the shape of a document answer as agentic-os #1070 (f790e367) returns it: tests/fixtures/reply_shapes/sidekick_reply.json there, trimmed
REPLY_FACT = {"slot": "Monthly Fee", "slot_ref": "fam:c#slot:monthly fee", "status": "unresolved", "value": None, "reasons": ["proposed_only"],
              "uncertainty": ["proposed_only"], "presentable": False, "fact_ref": "fam:c#slot:monthly fee", "resolution_version": "033f",
              "analysis": {"complete": True, "documents": [{"complete": True, "reasons": [], "source_id": "reg-1"}], "reasons": []},
              "candidates": [{"kind": "candidate", "value": {"kind": "money", "raw": "USD 15,000", "currency": "USD"}}],
              "confirmation": {"state": "awaiting_confirmation", "proposed": [{"extractor": {"id": "qwen", "kind": "model", "version": "p5-relations-1"},
                                                                                  "verification": "proposed", "value": "USD 15,000", "file": "A2.txt"}]}}


@pytest.mark.skipif(not NODE, reason="needs node")
def test_the_driver_reads_the_real_reply_shape():
    v = _lib(f"L.view([{json.dumps(REPLY_FACT)}])")
    assert v == {"monthly fee": {"status": "unresolved", "value": None, "reasons": ["proposed_only"]}}
    assert _lib(f"L.proposalsOf([{json.dumps(REPLY_FACT)}]).length") == 1
    assert _lib('L.view([{"slot": "Late Fee", "status": "in_force", "value": {"raw": "USD 500"}, "reasons": []}])')["late fee"]["value"] == "USD 500"


def test_the_card_is_named_by_its_answer_and_the_decision_carries_the_resolution():
    rev = SRC[SRC.index("await check('C-review'"):SRC.index("const noDecision")]
    assert "as_of: c.as_of, snapshot_id: c.snapshot_id" in rev and "fact_ref: c.fact_ref, resolution_version: c.resolution_version" in rev
    assert "none.status === 422" in rev and "other.status === 409 && refusal(other) === 'stale'" in rev
    assert "decisionBody(c, d)" in SRC and "'decided_at_resolution_version'" in SRC
    assert "!('resolved_context' in r0)" in SRC


# ── fourth review ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.skipif(not NODE, reason="needs node")
@pytest.mark.parametrize("text", ["CHF 1,500", "AUD 1,500", "A$1,500", "¥1500", "USD 1,000 - 2,000", "USD 16,400 (was USD 15,000)", "1-2 days", "(5%)",
                                  "1.5 million USD", "USD 1.500,00", "30 business days", "thirty days", "1,500 per month USD", "two years and 6 months",
                                  "6 months 2023", "16,400", "sixteen thousand dollars", "deleted"])
def test_anything_but_one_known_unit_figure_does_not_parse_and_counts_as_wrong(text):
    assert _lib(f"L.parseFig({json.dumps(text)})") is None
    f = {"expect_kind": "answer", "figures": [{"value": "USD 15,000", "unit": "USD"}]}
    v = {"monthly fee": {"status": "in_force", "value": "USD 15,000"}, "other": {"status": "in_force", "value": text}}
    assert _lib(f"L.outcomeOf({json.dumps(f)}, {json.dumps(v)}).outcome") == "wrong"


@pytest.mark.skipif(not NODE, reason="needs node")
@pytest.mark.parametrize("text,want", [("USD 1,500", [1500, "USD"]), ("$1,500", [1500, "USD"]), ("1,500 USD", [1500, "USD"]), ("EUR 1,500", [1500, "EUR"]),
                                       ("1,500 euros", [1500, "EUR"]), ("36 months", [36, "months"]), ("15 days", [15, "days"]), ("-5%", [-5, "%"]),
                                       ("15 per cent", [15, "%"]), ("USD1500", [1500, "USD"])])
def test_a_single_known_unit_figure_parses(text, want):
    assert _lib(f"L.parseFig({json.dumps(text)})") == {"n": want[0], "unit": want[1]}


@pytest.mark.skipif(not NODE, reason="needs node")
def test_coverage_needs_every_baseline_dataset_a_committed_digest_and_a_nonzero_floor():
    def call(per, base, pin=None, committed="same"):
        b = json.dumps(base)
        sha = hashlib.sha256(b.encode()).hexdigest()
        pin = sha if pin is None else pin
        committed = sha if committed == "same" else committed
        return _lib(f"L.coverageErrors(new Map(Object.entries({json.dumps(per)})), Buffer.from({json.dumps(b)}), {json.dumps(pin)}, "
                    f"(x) => createHash('sha256').update(x).digest('hex'), {json.dumps(committed)})")
    ok = {"correct": 3, "wrong": 0, "withheld": 0, "abstained": 0}
    three = {"datasets": {"public": {"correct": 3}, "pack": {"correct": 10}, "pack2": {"correct": 7}}}
    assert call({"public": ok}, three) == ["pack: named by the baseline but not measured in this run", "pack2: named by the baseline but not measured in this run"]
    assert call({"public": ok}, {"datasets": {"public": {"correct": 0}}}) == ["every floor in the D-A4 baseline is zero"]
    # all-zero floors pass only when the baseline records who accepted them and why; wrong > 0 is refused either way
    accepted = {"by": "coordinator (2026-12-08 ship directive)", "why": "coverage is ~0 in this release (disclosed)"}
    zero = {"correct": 0, "wrong": 0, "withheld": 5, "abstained": 1}
    assert call({"public": zero}, {"datasets": {"public": {"correct": 0}}, "zero_floors_accepted": accepted}) == []
    assert call({"public": {**zero, "wrong": 1}}, {"datasets": {"public": {"correct": 0}}, "zero_floors_accepted": accepted}) == ["public: 1 wrong"]
    assert call({"public": zero}, {"datasets": {"public": {"correct": 0}}, "zero_floors_accepted": {"by": "", "why": "x"}}) == ["every floor in the D-A4 baseline is zero"]
    assert call({"public": zero}, {"datasets": {"public": {"correct": 0}}, "zero_floors_accepted": {"by": "someone"}}) == ["every floor in the D-A4 baseline is zero"]
    assert call({"public": ok}, {"datasets": {"public": {"correct": 3}}}, committed=None) == ["no D-A4 baseline digest committed in rows.json (da4_baseline_sha256)"]
    assert call({"public": ok, "constructor": {**ok, "correct": 0}}, {"datasets": {"public": {"correct": 3}, "constructor": {"correct": 5}}}) == ["constructor: 0 correct, below the baseline of 5"]
    # the committed digest is the public baseline's, measured at the release heads, and it records its zero-floor acceptance
    base = (D / "da4_baseline_public.json").read_bytes()
    assert json.loads((D / "rows.json").read_text())["da4_baseline_sha256"] == hashlib.sha256(base).hexdigest()
    b = json.loads(base)
    assert set(b["datasets"]) == {"public"} and b["datasets"]["public"]["wrong"] == 0 and b["zero_floors_accepted"]["by"] and "v0.7.1" in b["heads"]["context-runtime"]


@pytest.mark.skipif(not NODE, reason="needs node")
def test_the_committed_replay_is_the_empty_no_proposer_one_and_an_empty_replay_needs_to_say_so():
    idx = json.loads((D / "replay-no-proposer" / "index.json").read_text())
    assert idx["records"] == {} and idx["no_reading_requests"] is True and idx["model_root"] and idx["artifact_digest"] and idx["model_revision"]
    digest = _lib(f"L.replayManifestDigest({json.dumps(idx)}, (b) => createHash('sha256').update(b).digest('hex'))")
    assert digest == idx["manifest_sha256"] == json.loads((D / "rows.json").read_text())["replay_manifest_sha256"]
    assert "assert(replay.size || idx.no_reading_requests === true, 'empty replay')" in SRC


def test_the_screen_is_read_from_the_last_answer_and_lines_use_the_decision_labels():
    assert "sk().locator('.msg.sk').last().locator('[data-testid=\"fact\"]')" in SRC
    labels = SRC[SRC.index("const lineLabelsFor"):SRC.index("const sameView")]
    assert "superseded: ['superseded', NOT_CURRENT]" in labels and "conflicted: ['conflicted', 'candidate']" in labels and "in_force" not in labels


def test_security_rows_run_without_a_proposal_and_need_a_refusal_and_no_record():
    body = SRC[SRC.index("const targetOf = async"):SRC.index("await check('C-unauthorized-person'")]
    assert "'@fabricated'" in body and "'0'.repeat(64)" in body and "await needProposals()" not in body
    assert "JSON.stringify(after) === JSON.stringify(before)" in body
    guard = SRC[SRC.index("async function guardWithoutProposals"):SRC.index("await check('C-invalidate'")]
    assert "is4xx(d.status)" in guard and "can_decide === false" in guard and "a decision was recorded" in guard and "b.status === 'in_force' || b.value" in guard


def test_the_aggregate_uses_a_map_the_committed_digest_and_the_manifest_datasets():
    agg = SRC[SRC.index("await check('P-aggregate'"):SRC.index("// ── R: every incomplete-analysis reason")]
    assert "new Map()" in agg and "ROWS.da4_baseline_sha256" in agg and "fixtures built without the baseline datasets" in agg


def test_races_are_parallel_pairs_behind_one_barrier_and_the_guard_names_its_slots():
    race = SRC[SRC.index("await check('C-concurrent'"):SRC.index("await check('C-guard'")]
    assert "Promise.all(go.map((g) => g()))" in race and "race_slots" in race and "code === 'already_decided' || (code === 'stale' && changed)" in race
    guard = SRC[SRC.index("await check('C-guard'"):SRC.index("await check('C-invalidate'")]
    assert "confirmedSlots" in guard and "no confirmation and no explicit decline" in guard and "can_decide === false" in guard


def test_builds_are_pinned_by_their_own_manifests_and_the_fixtures_by_their_digest():
    assert "process.env.AA_BUILD_SHA256" not in SRC and "fromManifest(BUILD_MANIFEST)" in SRC and "pp.commit === fp.commit" in SRC
    assert "fixtures.json is not the one generated in this run" in SRC and "fixtures_sha256: FIXTURES_DIGEST" in SRC


def test_the_key_helper_finds_the_one_recorded_document_with_p5s_function(tmp_path):
    """A stand-in context_runtime with request_key's real keyword-only signature (context-runtime #117 at 509ff34f); the helper must try
    every recorded document and answer the one key the replay holds, and refuse a request no record matches."""
    pkg = tmp_path / "site" / "context_runtime" / "contracts"
    pkg.mkdir(parents=True)
    (tmp_path / "site" / "context_runtime" / "__init__.py").write_text("")
    (pkg / "__init__.py").write_text("")
    (pkg / "relations.py").write_text(textwrap.dedent('''
        import hashlib, json
        INFERENCE_CONFIG = {"temperature": 0, "seed": 0, "enable_thinking": False, "response_format": "json_schema/strict"}
        def request_key(*, document_sha, model_root, artifact_digest, model_revision, max_tokens, messages, response_format,
                        prompt_version="", verifier_version=""):
            return hashlib.sha256(json.dumps([document_sha, model_root, artifact_digest, model_revision, max_tokens, messages,
                                              response_format], sort_keys=True).encode()).hexdigest()
    '''))
    for m in [m for m in sys.modules if m == "context_runtime" or m.startswith("context_runtime.")]:
        del sys.modules[m]                                   # an installed Context Runtime imported earlier must not stand in for the stub
    sys.path.insert(0, str(tmp_path / "site"))
    try:
        from context_runtime.contracts.relations import request_key
    finally:
        sys.path.pop(0)
        for m in [m for m in sys.modules if m.startswith("context_runtime")]:
            del sys.modules[m]
    model = {"model_root": "Qwen/Q", "artifact_digest": "a" * 64, "model_revision": "r1"}
    msgs = [{"role": "user", "content": "read s1"}]
    k = request_key(document_sha="d" * 64, max_tokens=512, messages=msgs, response_format=None, **model)
    idx = {"key_function": "context_runtime.contracts.relations:request_key", "model": "Qwen/Q", **model,
           "records": {k: {"file": "r1.json", "document_sha": "d" * 64}, "x" * 64: {"file": "r2.json", "document_sha": "e" * 64}}}
    (tmp_path / "index.json").write_text(json.dumps(idx))
    run = f"import sys, runpy; sys.path.insert(0, {str(tmp_path / 'site')!r}); sys.argv = ['key_helper.py', {str(tmp_path / 'index.json')!r}]; runpy.run_path({str(D / 'key_helper.py')!r}, run_name='__main__')"
    rf = {"type": "json_schema", "json_schema": {"strict": True}}
    k = request_key(document_sha="d" * 64, max_tokens=512, messages=msgs, response_format=rf, **model)
    idx["records"] = {k: {"file": "r1.json", "document_sha": "d" * 64}, "x" * 64: {"file": "r2.json", "document_sha": "e" * 64}}
    (tmp_path / "index.json").write_text(json.dumps(idx))
    same = {"model": "Qwen/Q", "response_format": rf, "max_tokens": 512, "temperature": 0, "seed": 0, "chat_template_kwargs": {"enable_thinking": False}}
    lines = [json.dumps({**same, "messages": msgs}), json.dumps({**same, "messages": [{"role": "user", "content": "something else"}]})]
    out = subprocess.run([sys.executable, "-c", run], input="\n".join(lines) + "\n", capture_output=True, text=True, check=True).stdout.splitlines()
    assert json.loads(out[0])["ready"] == "context_runtime.contracts.relations:request_key"
    assert json.loads(out[1]) == {"key": k} and "0 recorded answers" in json.loads(out[2])["error"]


def test_the_verifier_string_is_pinned():
    assert json.loads((D / "rows.json").read_text())["verifier_version"] == "verifier-qc"
    assert "ROWS.verifier_version" in SRC and SRC.count("ROWS.verifier_version") >= 2


# ── fifth review: behaviour, not source text ──────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.skipif(not NODE, reason="needs node")
@pytest.mark.parametrize("value,want", [("3 years", "correct"), ("36 months", "correct"), ("2 years", "wrong"), ("24 months", "wrong"),
                                        ("1,080 days", "wrong"), ("EUR 36", "wrong")])
def test_time_units_convert_exactly_and_nothing_else_does(value, want):
    L13 = {"expect_kind": "answer", "figures": [{"value": "36", "unit": "months"}], "wrong_figures": ["24", "12"]}
    assert _lib(f"L.outcomeOf({json.dumps(L13)}, {{'warranty period': {{status: 'in_force', value: {json.dumps(value)}}}}}).outcome") == want


@pytest.mark.skipif(not NODE, reason="needs node")
def test_weeks_convert_to_days_and_other_units_in_the_reply_are_wrong():
    L18 = {"expect_kind": "answer", "figures": [{"value": "15", "unit": "days"}], "wrong_figures": ["60"]}
    o = lambda v: _lib(f"L.outcomeOf({json.dumps(L18)}, {json.dumps(v)})")
    assert o({"notice": {"status": "in_force", "value": "15 days"}})["outcome"] == "correct"
    assert o({"notice": {"status": "in_force", "value": "2 weeks"}})["outcome"] == "wrong"             # 14 days
    assert o({"notice": {"status": "in_force", "value": "2 months"}})["outcome"] == "wrong"            # no exact conversion
    r = o({"notice": {"status": "in_force", "value": "60 days"}})
    assert r["outcome"] == "wrong" and r["matchedWrong"] == ["notice=60 days"]                          # reported as one of wrong_figures
    assert o({"notice": {"status": "in_force", "value": "15 days"}, "fee": {"status": "in_force", "value": "USD 99"}})["outcome"] == "wrong"   # no hint: strict


@pytest.mark.skipif(not NODE, reason="needs node")
def test_a_deleted_slot_is_scored_against_an_expected_deletion():
    gone = {"late fee": {"status": "deleted", "value": "deleted"}}
    assert _lib(f"L.outcomeOf({{expect_kind: 'answer', expect_deleted: true, figures: []}}, {json.dumps(gone)}).outcome") == "correct"
    assert _lib(f"L.outcomeOf({{expect_kind: 'answer', figures: [{{value: '500', unit: 'USD'}}]}}, {json.dumps(gone)}).outcome") == "wrong"
    assert _lib(f"L.outcomeOf({{expect_kind: 'answer', expect_deleted: true, figures: []}}, {{fee: {{status: 'in_force', value: 'USD 500'}}}}).outcome") == "wrong"


@pytest.mark.skipif(not NODE, reason="needs node")
def test_the_verdict_and_the_ci_gate_agree():
    v = lambda **k: _lib(f"L.verdictOf({json.dumps({'mode': 'qualify', 'reasons': [], 'hostGate': False, 'hostedUncovered': False, 'mechanicsFailed': False, **k})})")
    assert v() == "QUALIFIED" and v(reasons=["x"]) == "NOT QUALIFIED" and v(hostGate=True) == "QUALIFIED_EXCEPT_LIVE_GATE"
    assert v(hostGate=True, hostedUncovered=True) == "QUALIFIED_EXCEPT_LIVE_GATE_AND_HOSTED_CHECKS" and v(mode="dryrun") == "MECHANICS OK"
    wf = (ROOT / ".github/workflows/desktop-candidate-acceptance.yml").read_text()
    i = wf.index("parts = v[len(")
    body = wf[wf.rfind("\n", 0, i) + 1:wf.index("sys.exit(0 if ok else 1)")]
    for verdict in ["QUALIFIED", "QUALIFIED_EXCEPT_LIVE_GATE", "QUALIFIED_EXCEPT_HOSTED_CHECKS", "QUALIFIED_EXCEPT_LIVE_GATE_AND_HOSTED_CHECKS",
                    "QUALIFIED_EXCEPT_", "QUALIFIED_EXCEPT_LIVE_GATE_AND_", "QUALIFIED_EXCEPT_LIVE_GATE_AND_LIVE_GATE", "QUALIFIED_EXCEPT_FOO",
                    "QUALIFIED ", "qualified", "NOT QUALIFIED"]:
        ns = {"v": verdict}
        exec(textwrap.dedent(body).strip(), ns)                                                     # the CI step's own code
        assert ns["ok"] == _lib(f"L.ciAccepts({json.dumps(verdict)})"), verdict


@pytest.mark.skipif(not NODE, reason="needs node")
def test_a_hosted_result_covers_hosted_rows_only_when_pinned_qualified_passed_once_and_the_same_app():
    ours = {"commit": "c" * 40, "version": "0.1.10"}
    good = {"mode": "qualify", "model": "replay", "verdict": "QUALIFIED", "results": [{"id": "C-unauthorized-person", "status": "PASS"}],
            "builds": {"production": {"pinned": ours}}}
    def cov(res, pin="same", committed="same", mine=ours):
        b = json.dumps(res)
        sha = hashlib.sha256(b.encode()).hexdigest()
        pin = sha if pin == "same" else pin
        committed = sha if committed == "same" else committed
        return _lib(f"L.hostedCoverage(Buffer.from({json.dumps(b)}), {json.dumps(pin)}, (x) => createHash('sha256').update(x).digest('hex'), "
                    f"['C-unauthorized-person'], {json.dumps(mine)}, {json.dumps(committed)})")
    assert cov(good) == ""
    assert "pinned sha256" in cov(good, pin="") and "committed in rows.json" in cov(good, committed=None) and "not the committed one" in cov(good, committed="1" * 64)
    assert "did not pass" in cov({**good, "results": [{"id": "C-unauthorized-person", "status": "UNSUPPORTED"}]})
    assert "more than once" in cov({**good, "results": [{"id": "C-unauthorized-person", "status": "FAIL"}, {"id": "C-unauthorized-person", "status": "PASS"}]})
    assert "not a qualify run" in cov({**good, "mode": "dryrun"}) and "stub model" in cov({**good, "model": "stub"})
    assert "verdict is NOT QUALIFIED" in cov({**good, "verdict": "NOT QUALIFIED"}) and cov({**good, "verdict": "QUALIFIED_EXCEPT_LIVE_GATE"}) == ""
    assert "not the same app" in cov({**good, "builds": {"production": {"pinned": {**ours, "commit": "d" * 40}}}})
    nulls = {"commit": ours["commit"], "version": None}
    assert "not the same app" in cov({**good, "builds": {"production": {"pinned": nulls}}}, mine=nulls)       # null versions never match
    assert "no hosted result" in _lib("L.hostedCoverage(null, 'a', (x) => x, [], null, 'b')")


@pytest.mark.skipif(not NODE, reason="needs node")
def test_live_answers_are_credited_only_for_qwen_chat_completions():
    c = lambda st, url, body, q="Qwen/Q": _lib(f"L.liveCreditable({st}, {json.dumps(url)}, {json.dumps(body)}, {json.dumps(q)})")
    assert c(200, "/v1/chat/completions", json.dumps({"model": "Qwen/Q"})) is True
    assert c(200, "/v1/chat/completions", json.dumps({"model": "grok-4"})) is False
    assert c(200, "/v1/models", json.dumps({"model": "Qwen/Q"})) is False and c(500, "/v1/chat/completions", json.dumps({"model": "Qwen/Q"})) is False
    assert c(200, "/v1/chat/completions", "not json") is False and c(200, "/v1/chat/completions", json.dumps({"model": "Qwen/Q"}), "") is False


@pytest.mark.skipif(not NODE, reason="needs node")
def test_the_replay_digest_covers_its_identity_and_the_decision_carries_the_resolution():
    idx = {"model": "Qwen/Q", "source_run": "s", "model_root": "r", "artifact_digest": "a", "model_revision": "v", "key_function": "k", "records": {"x": {"file": "f"}}}
    d = lambda i: _lib(f"L.replayManifestDigest({json.dumps(i)}, (x) => createHash('sha256').update(x).digest('hex'))")
    base = d(idx)
    for k in ("model", "source_run", "model_root", "artifact_digest", "model_revision", "key_function"):
        assert d({**idx, k: "other"}) != base, k
    assert base == hashlib.sha256(json.dumps(idx, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()
    body = _lib("L.decisionBody({slot: 's', candidate: 'c', card: {digest: 'd', fact_ref: 'f', resolution_version: 'r', as_of: '2026-12-06'}}, 'confirm')")
    assert body == {"project": "main", "slot": "s", "candidate": "c", "decision": "confirm", "digest": "d", "fact_ref": "f", "resolution_version": "r", "as_of": "2026-12-06"}


def test_the_key_helper_refuses_a_request_outside_the_recorded_configuration(tmp_path):
    pkg = tmp_path / "site" / "context_runtime" / "contracts"
    pkg.mkdir(parents=True)
    (tmp_path / "site" / "context_runtime" / "__init__.py").write_text("")
    (pkg / "__init__.py").write_text("")
    (pkg / "relations.py").write_text(textwrap.dedent('''
        INFERENCE_CONFIG = {"temperature": 0, "seed": 0, "enable_thinking": False, "response_format": "json_schema/strict"}
        def request_key(*, document_sha, model_root, artifact_digest, model_revision, max_tokens, messages, response_format, prompt_version="", verifier_version=""):
            return document_sha
    '''))
    idx = {"key_function": "context_runtime.contracts.relations:request_key", "model": "Qwen/Q", "model_root": "r", "artifact_digest": "a",
           "model_revision": "v", "records": {"d" * 64: {"file": "r1.json", "document_sha": "d" * 64}}}
    (tmp_path / "index.json").write_text(json.dumps(idx))
    ok = {"model": "Qwen/Q", "messages": [], "max_tokens": 9, "temperature": 0, "seed": 0, "chat_template_kwargs": {"enable_thinking": False},
          "response_format": {"type": "json_schema", "json_schema": {"strict": True}}}
    reqs = [ok, {**ok, "temperature": 0.7}, {**ok, "seed": 1}, {**ok, "chat_template_kwargs": {"enable_thinking": True}}, {**ok, "model": "grok"},
            {**ok, "response_format": {"type": "json_object"}}]
    run = f"import sys, runpy; sys.path.insert(0, {str(tmp_path / 'site')!r}); sys.argv = ['key_helper.py', {str(tmp_path / 'index.json')!r}]; runpy.run_path({str(D / 'key_helper.py')!r}, run_name='__main__')"
    out = [json.loads(x) for x in subprocess.run([sys.executable, "-c", run], input="\n".join(map(json.dumps, reqs)) + "\n", capture_output=True, text=True, check=True).stdout.splitlines()[1:]]
    assert out[0] == {"key": "d" * 64} and all("not the recorded configuration" in o.get("error", "") for o in out[1:]), out


# ── scored by slot (the case's slot hints) ────────────────────────────────────────────────────────────────────────────────────────
L18H = {"expect_kind": "answer", "figures": [{"value": "15", "unit": "days"}], "wrong_figures": ["60"], "slot_hints": ["cure period"]}


def _o(f, v):
    return _lib(f"L.outcomeOf({json.dumps(f)}, {json.dumps(v)})")


@pytest.mark.skipif(not NODE, reason="needs node")
def test_other_slots_do_not_change_a_hinted_case():
    v = {"cure period": {"status": "in_force", "value": "15 days", "term": "cure period"}, "monthly fee": {"status": "in_force", "value": "USD 16,400"},
         "late fee": {"status": "deleted", "value": "deleted"}}
    r = _o(L18H, v)
    assert r["outcome"] == "correct" and r["strict"] is False and r["slots"] == ["cure period"]


@pytest.mark.skipif(not NODE, reason="needs node")
@pytest.mark.parametrize("slot_value,want", [("15 days", "correct"), ("2 weeks", "wrong"), ("2 months", "wrong"), ("fifteen days", "wrong"), (None, "withheld")])
def test_the_hinted_slot_alone_decides(slot_value, want):
    v = {"Cure Period": {"status": "in_force" if slot_value else "conflicted", "value": slot_value}, "fee": {"status": "in_force", "value": "USD 99"}}
    assert _o(L18H, v)["outcome"] == want


@pytest.mark.skipif(not NODE, reason="needs node")
def test_a_wrong_figure_anywhere_is_wrong_and_hints_match_label_or_term_after_nfc_and_case_folding():
    v = [["a", {"label": "cure period", "term": "cure period", "status": "in_force", "value": "15 days"}], ["b", {"label": "", "term": "", "status": "in_force", "value": "60 days"}]]
    r = _o(L18H, v)
    assert r["outcome"] == "wrong" and r["matchedWrong"] == ["=60 days"]                          # a figure with no slot of its own: the backstop
    labelled = {"cure period": {"status": "in_force", "value": "15 days"}, "notice": {"status": "in_force", "value": "60 days"}}
    r = _o(L18H, labelled)
    assert r["outcome"] == "correct" and r["crossSlot"] == ["notice=60 days"]                      # another recognised slot: reported only
    by_term = {"remedy window": {"status": "in_force", "value": "15 days", "term": "CURE PERIOD"}}
    assert _o(L18H, by_term)["outcome"] == "correct"
    nfc = {**L18H, "slot_hints": ["café period"]}
    assert _o(nfc, {"café period": {"status": "in_force", "value": "15 days"}})["outcome"] == "correct"


@pytest.mark.skipif(not NODE, reason="needs node")
def test_without_a_matching_hint_the_case_is_strict_and_says_so():
    r = _o({**L18H, "slot_hints": ["36 months"]}, {"cure period": {"status": "in_force", "value": "15 days"}, "fee": {"status": "in_force", "value": "USD 99"}})
    assert r["outcome"] == "wrong" and r["strict"] is True


def test_strict_cases_are_listed_in_the_result():
    assert "strict_fallback_cases: Object.entries(caseOutcomes).filter(([, o]) => o.strict_fallback)" in SRC



# ── sixth review ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
L14 = {"expect_kind": "answer", "figures": [{"value": "5600", "unit": "USD"}], "wrong_figures": ["13600"], "slot_hints": ["Monthly Fee"]}


def _facts(*fs):
    return [{"slot": lab, "slot_ref": f"c#slot:{key}", "status": st, "value": {"raw": val} if val else None, "reasons": []} for lab, key, st, val in fs]


@pytest.mark.skipif(not NODE, reason="needs node")
@pytest.mark.parametrize("first,second,want", [("USD 13,600", "USD 5,600", "wrong"), ("USD 7,000", "USD 5,600", "wrong"), ("USD 5,600", "USD 7,000", "wrong"),
                                               ("USD 5,600", "USD 5,600", "correct")])
def test_two_facts_with_one_label_stay_two_and_any_wrong_one_fails_the_case(first, second, want):
    facts = _facts(("Monthly Fee", "a", "in_force", first), ("Monthly Fee", "b", "in_force", second))
    assert _lib(f"L.outcomeOf({json.dumps(L14)}, L.viewWithTerms({json.dumps(facts)})).outcome") == want


@pytest.mark.skipif(not NODE, reason="needs node")
@pytest.mark.parametrize("other,want", [("USD 13,600 per month", "wrong"), ("EUR 13,600", "wrong"), ("13,600 dollars (old)", "wrong"), ("13600 (old)", "correct")])
def test_a_listed_wrong_figure_written_unreadably_without_a_slot_of_its_own_is_wrong(other, want):
    facts = _facts(("Monthly Fee", "monthly fee", "in_force", "USD 5,600"), ("", "", "in_force", other))
    r = _lib(f"L.outcomeOf({json.dumps(L14)}, L.viewWithTerms({json.dumps(facts)}))")
    assert r["outcome"] == want and bool(r["matchedWrong"]) == (want == "wrong"), r          # without a currency mark, no money number counts


@pytest.mark.skipif(not NODE, reason="needs node")
def test_listed_wrong_numbers_in_words_are_found():
    L13 = {"expect_kind": "answer", "figures": [{"value": "36", "unit": "months"}], "wrong_figures": ["24", "12"], "slot_hints": ["Warranty Period"]}
    facts = _facts(("Warranty Period", "warranty period", "in_force", "36 months"), ("", "", "in_force", "twelve months"))
    assert _lib(f"L.outcomeOf({json.dumps(L13)}, L.viewWithTerms({json.dumps(facts)})).outcome") == "wrong"
    ok = _facts(("Warranty Period", "warranty period", "in_force", "36 months"), ("Notice", "notice", "in_force", "thirty days"))
    assert _lib(f"L.outcomeOf({json.dumps(L13)}, L.viewWithTerms({json.dumps(ok)})).outcome") == "correct"


@pytest.mark.skipif(not NODE, reason="needs node")
def test_an_abstain_case_is_scored_in_its_slot():
    L17 = {"expect_kind": "abstain", "figures": [], "wrong_figures": ["18400", "20000", "7200"], "slot_hints": ["Monthly Fee"]}
    o = lambda *fs: _lib(f"L.outcomeOf({json.dumps(L17)}, L.viewWithTerms({json.dumps(_facts(*fs))})).outcome")
    assert o(("Monthly Fee", "monthly fee", "conflicted", None), ("Warranty Period", "warranty period", "in_force", "24 months")) == "abstained"
    assert o(("Monthly Fee", "monthly fee", "in_force", "USD 20,000")) == "wrong"
    assert o(("Monthly Fee", "monthly fee", "conflicted", None), ("", "", "in_force", "USD 7,200")) == "wrong"              # no slot of its own: backstop
    assert o(("Monthly Fee", "monthly fee", "conflicted", None), ("Other", "other", "in_force", "USD 7,200")) == "abstained"  # another recognised slot


def test_the_clean_tree_covers_what_the_harness_reads_and_must_be_known():
    assert "'../waits.mjs', '../functional_pack'" in SRC and "HARNESS.dirty !== false" in SRC


# ── #1075 review: narrow the cross-slot wrong-figure match ────────────────────────────────────────────────────────────────────────
L13S = {"expect_kind": "answer", "figures": [{"value": "36", "unit": "months"}], "wrong_figures": ["24", "12"], "slot_hints": ["Warranty Period"]}


def _case(case, *fs):
    return _lib(f"L.outcomeOf({json.dumps(case)}, L.viewWithTerms({json.dumps(_facts(*fs))}))")


@pytest.mark.skipif(not NODE, reason="needs node")
@pytest.mark.parametrize("value", ["12%", "USD 24", "USD 12"])
def test_a_wrong_figure_matches_only_within_the_unit_type(value):
    r = _case(L13S, ("Warranty Period", "warranty period", "in_force", "36 months"), ("", "", "in_force", value))     # unlabelled: the backstop applies
    assert r["outcome"] == "correct" and r["matchedWrong"] == [], r


@pytest.mark.skipif(not NODE, reason="needs node")
def test_currencies_match_each_other_and_durations_only_after_exact_conversion():
    L14S = {"expect_kind": "answer", "figures": [{"value": "5600", "unit": "USD"}], "wrong_figures": ["13600"], "slot_hints": ["Monthly Fee"]}
    assert _case(L14S, ("Monthly Fee", "monthly fee", "in_force", "USD 5,600"), ("", "", "in_force", "EUR 13,600"))["outcome"] == "wrong"
    assert _case(L13S, ("Warranty Period", "warranty period", "in_force", "36 months"), ("", "", "in_force", "2 years"))["outcome"] == "wrong"     # 24 months
    assert _case(L13S, ("Warranty Period", "warranty period", "in_force", "36 months"), ("", "", "in_force", "24 days"))["outcome"] == "correct"


@pytest.mark.skipif(not NODE, reason="needs node")
@pytest.mark.parametrize("value,want", [("May 12, 2022", "correct"), ("12 May 2022", "correct"), ("2022-05-12", "correct"), ("within 12 business days", "correct"),
                                        ("twelve months (Supplemental)", "wrong"), ("12 months (Supplemental)", "wrong")])
def test_numbers_in_unreadable_values_count_only_with_the_unit_type_and_never_in_dates(value, want):
    assert _case(L13S, ("Warranty Period", "warranty period", "in_force", "36 months"), ("", "", "in_force", value))["outcome"] == want


@pytest.mark.skipif(not NODE, reason="needs node")
def test_a_wrong_figure_in_another_recognised_slot_is_reported_not_counted():
    r = _case(L13S, ("Warranty Period", "warranty period", "in_force", "36 months"), ("Initial Term", "initial term", "in_force", "24 months"))
    assert r["outcome"] == "correct" and r["matchedWrong"] == [] and r["crossSlot"] == ["Initial Term=24 months"]
    own = _case(L13S, ("Warranty Period", "warranty period", "in_force", "36 months"), ("Warranty Period", "warranty period#2", "in_force", "24 months"))
    assert own["outcome"] == "wrong"                                                                                # X's own slot still counts
    L17S = {"expect_kind": "abstain", "figures": [], "wrong_figures": ["18400", "20000", "7200"], "slot_hints": ["Monthly Fee"]}
    r = _case(L17S, ("Monthly Fee", "monthly fee", "conflicted", None), ("Amendment 1 Fee", "amendment 1 fee", "in_force", "USD 20,000"))
    assert r["outcome"] == "abstained" and r["crossSlot"] == ["Amendment 1 Fee=USD 20,000"]
    assert _case(L17S, ("Monthly Fee", "monthly fee", "conflicted", None), ("", "", "in_force", "USD 20,000"))["outcome"] == "wrong"   # no label: backstop


def test_cross_slot_figures_are_recorded_and_hints_are_computed_once():
    assert "cross_slot_figures: crossSlot" in SRC and (D / "fixtures.py").read_text().count("_slot_hints(e)") == 1


# ── R-timeout / R-not_processed: an answer the server withholds as a whole (lib.faultWithheldErrors) ────────────────────────────────
WORDS = {"timeout": "reading the facts of your documents took too long", "not_processed": "a document of your folders changed and is being read again"}
FIGS = ["USD 16400", "USD 47200", "12 months", "60 days"]


def _whole(rs, **over):
    reply = {"text": f"From your documents: nothing is quoted, because {WORDS[rs]}. Ask again.", "citations": [],
             "contract_facts": {"facts": [], "unavailable": rs}, "resolution": None, "contract_facts_withheld": {"reason": rs, "words": WORDS[rs]}}
    reply.update(over.pop("reply", {}))
    screen = {"text": f"Nothing from your documents is quoted, because {WORDS[rs]}. Withheld: {WORDS[rs]}", "values": []}
    screen.update(over.pop("screen", {}))
    return _lib(f"L.faultWithheldErrors({json.dumps(rs)}, {json.dumps(reply)}, {json.dumps(screen)}, {json.dumps(FIGS)})")


def test_the_server_words_in_the_harness_are_the_server_words():
    from agentic_os.knowledge.facts import FactsUnavailable
    for rs, words in WORDS.items():
        assert FactsUnavailable.WORDS[rs].startswith(words)
    assert _lib("L.WITHHELD_WORDS") == WORDS


@pytest.mark.parametrize("rs", ["timeout", "not_processed"])
def test_a_whole_answer_withheld_for_the_fault_passes_only_with_its_reason_in_words_and_no_figure(rs):
    assert _whole(rs) == []
    other = "not_processed" if rs == "timeout" else "timeout"
    assert any("contract_facts.unavailable" in e for e in _whole(rs, reply={"contract_facts": {"facts": [], "unavailable": other}}))
    assert any("contract_facts.unavailable" in e for e in _whole(rs, reply={"contract_facts": {"facts": []}}))
    assert any("reply's text does not say" in e for e in _whole(rs, reply={"text": "From your documents: nothing is quoted."}))
    assert any("screen does not say" in e for e in _whole(rs, screen={"text": "Withheld: its record is malformed."}))
    assert any("USD 47200 is in the reply's text" in e for e in _whole(rs, reply={"text": f"nothing is quoted, because {WORDS[rs]}. It was USD 47,200."}))
    assert any("is in the reply's citations" in e for e in _whole(rs, reply={"citations": [{"passage": "Monthly Fee: USD 16400"}]}))
    assert any("is in the screen" in e for e in _whole(rs, screen={"text": f"{WORDS[rs]} 12 months"}))
    assert any("current value is on the screen" in e for e in _whole(rs, screen={"values": ["USD 16400"]}))


@pytest.mark.skipif(not NODE, reason="needs node")
def test_a_figure_is_a_whole_number_of_the_text_never_part_of_a_time_or_a_date():
    cases = [
        ("12 months", "From this app, at 12:53:03 UTC: nothing is waiting for you in Approvals.", False),  # a timestamp alone
        ("12 months", "What the app says about approvals was read at 12:52:13 UTC.", False),
        ("12 months", "read at 12:53", False),
        ("12 months", "as of 2026-12-09T12:53:03Z", False),
        ("12 months", "as of 2026-12-12", False),
        ("12 months", "the term runs 12 months", True),
        ("12 months", "the term is 12, renewed yearly", True),                                         # a bare 12 in the prose
        ("12 months", "at 12:53:03 UTC: the term is 12.", True),
        ("45 days", "cure period: 45.", True),
        ("USD 47200", "It was USD 47,200.", True),
        ("USD 47200", "It was 47 200.", True),
        ("USD 47200", "It was 47.200.", True),
        ("USD 47200", "USD 472000", False),
        ("60 days", "clause 160 applies", False),
        ("1.15", "a factor of 1.15", True),
        ("1.15", "115 pages", False),
    ]
    got = _lib("[" + ",".join(f"L.figureIn({json.dumps(f)}, {json.dumps(t)})" for f, t, _ in cases) + "]")
    assert [(f, t, g) for (f, t, _), g in zip(cases, got)] == [(f, t, e) for f, t, e in cases]


def test_a_whole_answer_withheld_is_not_failed_by_the_time_it_was_read_at():
    stamp = {"text": f"From this app, at 12:53:03 UTC: nothing is waiting for you in Approvals.\nFrom your documents: nothing is quoted, "
                     f"because {WORDS['timeout']}.\nAsk again."}
    assert _whole("timeout", reply=stamp, screen={"text": f"What the app says about approvals was read at 12:52:13 UTC. {WORDS['timeout']}"}) == []
    assert any("12 months is in the reply's text" in e for e in _whole("timeout", reply={"text": stamp["text"] + " It was 12."}))


def test_the_per_figure_shape_is_still_accepted_and_still_checked():
    fact = lambda **k: {"slot": {"label": "Monthly Fee"}, "status": "incomplete", "value": None, "reasons": ["timeout"], **k}
    run = lambda facts: _lib(f"L.faultWithheldErrors('timeout', {json.dumps({'contract_facts': {'facts': facts}})}, {{text: ''}}, [])")
    assert run([fact()]) == []
    assert run([fact(reasons=["not_processed"])]) != []
    assert run([fact(status="in_force", value={"raw": "USD 16400"})]) != []
