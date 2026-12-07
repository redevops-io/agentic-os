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
    assert "spawnSync(process.env.AA_PYTHON" not in SRC and "['-I', path.join(HERE, 'key_helper.py')]" in SRC


def test_the_key_helper_imports_nothing_it_is_told():
    src = (D / "key_helper.py").read_text()
    assert "sys.argv[1]" not in src.replace('sys.argv[1:] == ["--name"]', "")


def test_live_forwarding_refuses_redirects_and_grok_fallback_ports_and_credits_only_qwen_chat_completions():
    assert "redirect: 'manual'" in SRC and "['8010', '8011'].includes(u.port)" in SRC
    assert "AA_MODEL_LIVE_ENDPOINT" in SRC and "net.isIP(host)" in SRC
    fwd = SRC[SRC.index("const forward = async"):SRC.index("const unknown = ")]
    assert "chat\\/completions" in fwd and "=== LIVE_QWEN" in fwd and "credit(rid, 'live')" in fwd
    assert "rowCtx.models.add('live')" not in SRC                       # never credited for merely sending


def test_the_allow_list_needs_an_owner_and_the_exact_reason():
    assert "x.id && x.reason && x.owner" in SRC and "a.reason === r.detail" in SRC
    assert json.loads((D / "qualify_allowlist.json").read_text())["unsupported"] == []


def test_every_live_gate_row_is_an_inventory_row():
    rows = json.loads((D / "rows.json").read_text())
    assert set(rows["live_gate"]) <= set(rows["rows"]) and "K-consistency" in rows["live_gate"]


def test_a_non_owner_row_never_passes_without_sending_the_request():
    body = SRC[SRC.index("await check('C-unauthorized-person'"):]
    body = body[:body.index("await check('C-stale'")]
    assert "people" not in body and "raw(R_DECIDE" in body and "SECOND_PERSON" in body


def test_the_ci_step_is_a_gate_in_qualify_and_later_steps_always_run():
    wf = (ROOT / ".github/workflows/desktop-candidate-acceptance.yml").read_text()
    step = wf[wf.index("- name: Contract figures in the installed app (installed_facts)"):]
    assert "continue-on-error: ${{ inputs.installed_facts_mode != 'qualify' }}" in step[:800]
    assert "${{ inputs.installed_facts_mode }}" not in step[step.index("run: |"):step.index("run: |") + 1200]   # the mode reaches run: through env only
    later = step[step.index("- name: macOS - the same open-screen run in WebKit"):wf.index("\n  upgrade:") - wf.index("- name: Contract figures in the installed app")]
    for m in re.finditer(r"      - (?:name|uses): .*\n((?:        .*\n)*)", later):
        ifs = [l for l in m.group(1).splitlines() if l.startswith("        if: ")]
        assert ifs and ifs[0].startswith("        if: always()"), m.group(0)[:120]
    assert 'v in ("QUALIFIED", "QUALIFIED_EXCEPT_LIVE_GATE")' in wf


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
    subprocess.run([sys.executable, "-I", str(D / "fixtures.py"), str(fx)], check=True, capture_output=True)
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
           "records": recs, "manifest_sha256": hashlib.sha256(canon(recs).encode()).hexdigest()}
    idx.update(over)
    (d / "index.json").write_text(json.dumps(idx))
    return d


@needs_pw
@pytest.mark.parametrize("over,needle", [({"key_function": "os:system"}, "pinned function"), ({"model": "grok-4"}, "not recorded from the Qwen"),
                                         ({"manifest_sha256": "0" * 64}, "manifest digest"), ({"source_run": ""}, "names no source run")])
def test_a_replay_with_wrong_provenance_is_refused(tmp_path, over, needle):
    r = _run(tmp_path, {"AA_MODEL": "replay"}, ["--model-replay", str(_replay_dir(tmp_path, **over))])
    assert r["results"][0]["id"] == "HARNESS" and needle in r["results"][0]["detail"], r["results"][0]
