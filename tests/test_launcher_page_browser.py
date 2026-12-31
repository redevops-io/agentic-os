"""Headless-Chromium proxy test of the launcher page under its real CSP (RC3).

Serves `deploy/launcher/ui/` from a loopback server with the SAME Content-Security-Policy string that
`tauri.conf.json` configures (`app.security.csp`), with a stub `window.__TAURI__` (what Tauri injects through the
webview's initialization script, which is not subject to the page CSP), loads the page and asserts:
  * zero CSP violations (`securitypolicyviolation` events and console errors) while the page is used;
  * the page works: the six buttons call the stub with the right command names and show the answer;
  * the About / Legal view works from the keyboard against the fixture build record;
  * inline script, eval, inline handlers, inline style, form posts, base-tag injection, framing and requests to
    any other origin are blocked, and the "other origin" server sees zero requests;
  * axe-core: 0 violations at 560x640 and at a narrow width, light and dark, main, About, AI agents and Apps views;
  * the Mac App Store flavour (the stub answers `flavour` with "mas"): no Docker control and no Docker command, and the Folders
    view (paths as text, add through the launcher's panel, remove by id), axe included; it shows the Store name "rAIls Apps" and no
    candidate or Docker wording;
  * the Apps view, the same in every build: the suite's services from the configuration (the imported manifest), probed at their
    health paths, status as text, open through the launcher; the command that starts the suite (never run); the suite's model.env
    with Forget and, for copies not removed, a separate two-press control that first says where a key may remain;
  * in every build: the Model view (list models, roles, the credential store's words) and the connections in the Apps view
    (`config_action`: secret fields are password inputs, emptied after they are sent; the section is replaced by a note when the
    sidecar has no `config` command).

WHAT THIS PROXY CANNOT SHOW (UNVERIFIED until the native GUI acceptance run): the real WKWebView (macOS) and
WebView2 (Windows); the `tauri://localhost` / `http://tauri.localhost` origins; the `ipc:` custom-protocol fetch
and the postMessage fallback; Tauri's own header additions (it appends a 'sha256-...' source for app.js to
script-src, which is simulated by the second header variant below); Tauri's injected scripts; the ACL.

Runs only with RDO_BROWSER_TESTS=1 and when Playwright and a Chromium are available (otherwise skipped).
axe-core is read from the path in RDO_AXE_JS (axe.min.js); the axe test is skipped without it. Passing versions: 4.10.3 (the version the
acceptance workflows install) and 4.11.3, 106 passed with each (2026-11-29); 4.14.0, 120 passed with the mas-flavour tests and 128 with the Folders view (2026-12-16). The test reads whichever axe.min.js it is given and does not
enforce a version.
CI DOES NOT RUN THIS MODULE: no workflow sets RDO_BROWSER_TESTS or RDO_AXE_JS, so every test here is skipped in CI. The acceptance
workflows run a separate Node/Playwright runner (packaging/acceptance/ui_workflow.mjs). Run this module locally before a launcher change.
Run it with an `env -i` allowlist (PLAYWRIGHT_BROWSERS_PATH, a throwaway HOME/TMPDIR).
"""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import re
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "deploy" / "launcher" / "ui"
CONF = ROOT / "deploy" / "launcher" / "src-tauri" / "tauri.conf.json"
FIXTURE = ROOT / "tests" / "fixtures" / "launcher_about" / "Licenses"

if os.environ.get("RDO_BROWSER_TESTS") != "1":
    pytest.skip("set RDO_BROWSER_TESTS=1 to run the headless-browser tests", allow_module_level=True)
sync_api = pytest.importorskip("playwright.sync_api", reason="playwright is not installed")

CSP = json.loads(CONF.read_text(encoding="utf-8"))["app"]["security"]["csp"]
NOSNIFF = json.loads(CONF.read_text(encoding="utf-8"))["app"]["security"]["headers"]["X-Content-Type-Options"]


def _tauri_effective_csp() -> str:
    """The configured CSP plus the 'sha256-...' source Tauri appends to script-src for each embedded .js file."""
    js = (UI / "app.js").read_bytes().replace(b"\r\n", b"\n")
    h = base64.b64encode(hashlib.sha256(js).digest()).decode()
    return CSP.replace("script-src 'self'", f"script-src 'self' 'sha256-{h}'")


class _Server:
    """Loopback static server for a directory, with fixed response headers; records every requested path."""

    def __init__(self, directory: Path, headers: dict[str, str], extra: dict[str, bytes] | None = None):
        self.hits: list[str] = []
        extra = extra or {}
        outer = self

        class H(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *a, **kw):
                super().__init__(*a, directory=str(directory), **kw)

            def log_message(self, *a):  # quiet
                pass

            def end_headers(self):
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Cache-Control", "no-store")
                super().end_headers()

            def do_GET(self):
                outer.hits.append(self.path)
                if self.path in extra:  # a same-origin script the test adds: it runs UNDER the page CSP (unlike page.evaluate)
                    body = extra[self.path]
                    self.send_response(200)
                    self.send_header("Content-Type", "text/javascript")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                super().do_GET()

            def do_POST(self):
                outer.hits.append("POST " + self.path)
                self.send_response(204)
                self.end_headers()

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


# Runs as a same-origin external script (allowed by script-src 'self'), so eval and friends are judged by the page CSP.
PROBE = """
window.__probe = {};
try { window.__probe.eval = String(eval("1+1")); } catch (e) { window.__probe.eval = e.name; }
try { window.__probe.fn = String(new Function("return 3")()); } catch (e) { window.__probe.fn = e.name; }
window.__probe.timeout = "scheduled";
try { setTimeout("window.__pwn = 3", 0); } catch (e) { window.__probe.timeout = e.name; }
"""

STUB = """
(() => {
  const fixture = %(fixture)s;
  window.__calls = [];
  window.__polls = 0;                 // signin_requests is polled while the control plane runs: counted here, not in __calls
  window.__decisions = [];
  // another client of the same installation adds a copy waiting for removal (review of #1200, D-1)
  window.__otherClientAddsPending = (p) => { fixture.suiteEnv = fixture.suiteEnv || {}; (fixture.suiteEnv.pending = fixture.suiteEnv.pending || []).push(p); };
  window.__setAgents = (agents) => { fixture.agents = agents; };
  window.__viol = [];
  document.addEventListener("securitypolicyviolation", (e) =>
    window.__viol.push({directive: e.violatedDirective, blocked: e.blockedURI, effective: e.effectiveDirective}));
  window.__modelView = () => ({ok: true, credentials: {available: true}, serving: (fixture.modelEndpoints[0] || {}).id || null,
    endpoints: fixture.modelEndpoints, categories: {question: "the words you type to Sidekick", context: "entries from Your context",
    knowledge: "passages from documents you registered", app_state: "records and figures from your applications"}, ...(fixture.modelView || {})});
  window.__TAURI__ = { core: { invoke: (name, args) => {
    if (name === "signin_requests") window.__polls += 1; else window.__calls.push({name, args: args || {}});
    const mode = fixture.mode;
    switch (name) {
      case "signin_requests": {
        const w = fixture.signinRequests || {codes: [], contested: false};
        return Promise.resolve(JSON.stringify({running: true, waiting: w.codes.length, contested: w.contested}));
      }
      case "signin_decide": {           // the control plane's answer: how many waiting requests that code (or "*") decided
        window.__decisions.push(args);
        const w = fixture.signinRequests || {codes: [], contested: false};
        const before = w.codes.length;
        w.codes = args.code === "*" ? [] : w.codes.filter((c) => c !== args.code);
        if (!w.codes.length) w.contested = false;
        return Promise.resolve(JSON.stringify({decided: before - w.codes.length}));
      }
      case "device_report": return Promise.resolve("device report: ok");
      case "start_native": return Promise.resolve("http://127.0.0.1:55555/");
      case "open_ui": {
        const answer = args && args.linkOnly
          ? JSON.stringify({opened: "link", detail: "", link: "http://127.0.0.1:55555/"})
          : fixture.openUi || JSON.stringify({opened: "confirmed", detail: "", link: ""});
        return fixture.openUiDelayMs ? new Promise((r) => setTimeout(() => r(answer), fixture.openUiDelayMs)) : Promise.resolve(answer);
      }
      case "stop_native": return Promise.resolve("Stopped.");
      case "legacy_service_warning": return Promise.resolve(null);
      case "flavour": return Promise.resolve(fixture.flavour || "default");
      case "docker_available": return Promise.resolve(true);
      case "advanced_docker_up": return Promise.resolve("containers up");
      case "advanced_docker_down": return Promise.resolve("containers down");
      case "advanced_docker_purge": return Promise.resolve("containers purged");
      case "list_installable_apps": {
        if (fixture.appsFail === "list") return Promise.reject("the apps list could not be read");
        const listing = JSON.stringify({apps: [
          {profile: "revenue", label: "Revenue", tested_against: ["apps/outreach-engine"]},
          {profile: "intelligence", label: "Intelligence", tested_against: ["apps/growth-engine"]},
        ], unavailable: fixture.appsUnavailable || ""});
        return fixture.appsListDelayMs ? new Promise((r) => setTimeout(() => r(listing), fixture.appsListDelayMs)) : Promise.resolve(listing);
      }
      case "apps_status":
        if (fixture.appsFail === "status") return Promise.reject("docker compose ps failed");
        return Promise.resolve(JSON.stringify(fixture.appsActive || []));
      case "apply_selected_apps": return Promise.resolve("applied");
      case "agents_list": return Promise.resolve(JSON.stringify({agents: fixture.agents || []}));
      case "agents_connect": {
        const rec = {id: "agent_9", name: args.name, client: args.client, grants: ["projects.read", "missions.read", "sources.read"], created_at: 1.8e9, last_used_at: null, active: true};
        (fixture.agents = fixture.agents || []).push(rec);
        if (fixture.flavour === "mas") {         // the Store build: settings with the token, once; no token file
          const tok = "rla_TESTONLY_not_a_real_token";
          const stdio = {command: "/Applications/rAIls Apps.app/Contents/MacOS/rails-mcp", args: [], env: {RAILS_TOKEN: tok}};
          const setup = [{client: "claude-desktop", title: "Claude Desktop", kind: "json", advanced: false, where: "Claude Desktop: Settings, Developer, Edit Config.", text: JSON.stringify({mcpServers: {rails: stdio}}, null, 2)},
                         {client: "claude-code", title: "Claude Code", kind: "command", advanced: false, where: "Run this once in a terminal.", text: "claude mcp add --transport stdio --env RAILS_TOKEN=" + tok + " rails -- '/Applications/rAIls Apps.app/Contents/MacOS/rails-mcp'"}];
          if (fixture.agentPortHeld === false) {   // the app holds no agent port: no web address, and a note that says so
            return Promise.resolve(JSON.stringify({agent: rec, token_file: "", token: tok, token_shown_once: true, expires_in_days: 30, mcp_server: stdio,
              mcp_http: null, setup, setup_notes: ["No web address is offered: the app holds none of its agent ports (47615, 47616, 47617) right now."]}));
          }
          const web = {url: "http://127.0.0.1:47615/api/agent-gateway/mcp-http", headers: {Authorization: "Bearer " + tok}};
          setup.push({client: "http", title: "Advanced: web address (only for a client that cannot start a local command)", kind: "json", advanced: true,
                      where: "Use this only for a client that cannot start a local command. Any program on this Mac that takes the port first receives the token.",
                      text: JSON.stringify({mcpServers: {rails: web}}, null, 2)});
          return Promise.resolve(JSON.stringify({agent: rec, token_file: "", token: tok, token_shown_once: true, expires_in_days: 30, mcp_server: stdio,
            mcp_http: web, setup, setup_notes: []}));
        }
        if (fixture.agentFileSetup) {           // every other build with its bundled helper: the settings name the private token file, no token
          const tf = "/Users/example/Library/Application Support/io.redevops.agentic-apps/agents/tokens/agent_9.token";
          const stdio = {command: "/Applications/rAIls Apps.app/Contents/MacOS/rails-mcp", args: [], env: {RAILS_TOKEN_FILE: tf}};
          const setup = [{client: "claude-desktop", title: "Claude Desktop", kind: "json", advanced: false, where: "Claude Desktop: Settings, Developer, Edit Config.", text: JSON.stringify({mcpServers: {rails: stdio}}, null, 2)},
                         {client: "claude-code", title: "Claude Code", kind: "command", advanced: false, where: "Run this once in a terminal.", text: "claude mcp add --transport stdio --env RAILS_TOKEN_FILE='" + tf + "' rails -- '/Applications/rAIls Apps.app/Contents/MacOS/rails-mcp'"}];
          return Promise.resolve(JSON.stringify({agent: rec, token_file: tf, expires_in_days: 30, mcp_server: stdio, setup, setup_notes: []}));
        }
        return Promise.resolve(JSON.stringify({agent: rec, token_file: "/private/agent_9.token", expires_in_days: 30, mcp_server: {command: "node", args: ["bridge.js"], env: {RAILS_AGENT_TOKEN_FILE: "/private/agent_9.token"}}}));
      }
      case "agents_disconnect": {
        fixture.agents = (fixture.agents || []).map((a) => (a.id === args.id ? {...a, active: false} : a));
        return Promise.resolve(JSON.stringify({disconnected: true, id: args.id}));
      }
      // the Mac App Store flavour's Folders view (only that build registers these commands)
      case "folders_list": return Promise.resolve(JSON.stringify(fixture.folders));
      case "folders_choose": {
        if (fixture.chooseFails) return Promise.reject("macOS did not give access to that folder (error 1).");
        fixture.folders.push({id: "00000000c0de", path: "/Users/example/Downloads/contracts", state: "ok"});
        return Promise.resolve(1);
      }
      case "folders_remove": {
        fixture.folders = fixture.folders.filter((f) => f.id !== args.id);
        return Promise.resolve(null);
      }
      // the Mac App Store flavour's own identity (its Info.plist; only that build registers this command)
      case "store_identity": return Promise.resolve(JSON.stringify(fixture.storeIdentity));
      // the Mac App Store flavour's Model view (only that build registers these commands): answers shaped like `redevops-sidecar model`
      case "model_status": return Promise.resolve(JSON.stringify(window.__modelView()));
      case "model_detect": return Promise.resolve(JSON.stringify({ok: true, found: fixture.modelFound,
        checked: [{server: "Ollama", url: "http://127.0.0.1:11434", answered: fixture.modelFound.length > 0}, {server: "LM Studio", url: "http://127.0.0.1:1234", answered: false}]}));
      case "model_use_local": {
        const ep = {id: "me_00000000aa", url: args.url, model: args.model, boundary: "inside", categories: args.categories, key_env: "", key_stored: false};
        fixture.modelEndpoints.push(ep);
        return Promise.resolve(JSON.stringify({...window.__modelView(), authorization: ep}));
      }
      case "model_set_remote": {
        if (!/^https:\\/\\//.test(args.url) && !/^http:\\/\\/(127\\.|192\\.168\\.)/.test(args.url)) return Promise.reject("Any other address must use https://.");
        if (!args.allowExternal && /^https:/.test(args.url)) return Promise.resolve(JSON.stringify({ok: false, error: "external_not_allowed",
          words: "That address is outside your trust boundary: what you authorize would leave this computer's network. Confirm that you want this explicitly."}));
        if (args.model === "broken-model" && !args.saveAnyway) return Promise.resolve(JSON.stringify({ok: false, error: "test_failed",
          words: "The model list answered, but the model did not: <b>HTTP 404</b>.", check: {ok: false}}));
        window.__keysSent = (window.__keysSent || 0) + (args.key ? 1 : 0);
        const ep = {id: "me_00000000bb", url: args.url, model: args.model, boundary: "outside", categories: args.categories, key_env: "",
                    key_stored: !!args.key || !!fixture.modelKeptKey};
        fixture.modelEndpoints.push(ep);
        return Promise.resolve(JSON.stringify({...window.__modelView(), authorization: ep,
          check: args.saveAnyway ? {ok: false, words: "HTTP 404."} : {ok: true, words: "The model answered."}}));
      }
      case "model_test": return Promise.resolve(JSON.stringify({...window.__modelView(), test: args.id === "me_00000000bb"
        ? {ok: false, words: "The server refused the key (HTTP 401). Check the key.", status: 401, ms: 12}
        : {ok: true, words: "The model answered (42 ms).", status: 200, ms: 42}}));
      case "model_remove": {
        fixture.modelEndpoints = fixture.modelEndpoints.filter((e) => e.id !== args.id);
        return Promise.resolve(JSON.stringify({...window.__modelView(), revoked: true}));
      }
      // every build: the connections (answers shaped like `redevops-sidecar config`)
      case "config_action": {
        if (fixture.configMode === "unsupported") return Promise.resolve(JSON.stringify({ok: false, error: "unsupported", words: "no config command"}));
        const view = () => ({ok: true, schema: "aos.installation-config/v1", credentials: {available: true, store: "key-file",
          words: "Keys are kept encrypted in a file next to the app's data; anyone who can read your files can read them."},
          connections: fixture.connections, linked_services: fixture.linkedServices, suite: fixture.suite, suite_env: fixture.suiteEnv});
        const row = (p) => fixture.connections.find((r) => r.provider === p);
        switch (args.op) {
          case "status": return Promise.resolve(JSON.stringify(view()));
          case "connect": {
            window.__fieldsSent = (window.__fieldsSent || 0) + 1;
            const ok = (args.args.fields || {}).api_key === "good-key-QX7";
            if (ok) Object.assign(row(args.args.provider), {state: "VERIFIED_READ", health: "ok", verified: "Checked with Example CRM <b>now</b>", can_check: true, can_disconnect: true});
            return Promise.resolve(JSON.stringify({...view(), outcome: {provider: args.args.provider, verified: ok, detail: ok ? "" : "Example CRM refused the key."}}));
          }
          case "check": return Promise.resolve(JSON.stringify({...view(), outcome: {provider: args.args.provider, verified: true}}));
          case "disconnect": {
            Object.assign(row(args.args.provider), {state: "NOT_CONNECTED", health: "mut", verified: "", can_check: false, can_disconnect: false});
            return Promise.resolve(JSON.stringify(view()));
          }
          case "link": {
            if (!/^https:\\/\\//.test(args.args.url || "")) return Promise.resolve(JSON.stringify({ok: false, error: "bad_request", words: "Give an https:// address."}));
            fixture.linkedServices.push({id: args.args.id, label: args.args.label || args.args.id, url: args.args.url});
            return Promise.resolve(JSON.stringify(view()));
          }
          case "unlink": {
            fixture.linkedServices = fixture.linkedServices.filter((l) => l.id !== args.args.id);
            return Promise.resolve(JSON.stringify(view()));
          }
          case "import_manifest": {
            const a = args.args || {};
            if (!/aos\\.suite-manifest\\/v1/.test(a.manifest || "")) return Promise.resolve(JSON.stringify({ok: false, error: "bad_manifest", words: "That file is not a suite manifest."}));
            if (!a.keys) return Promise.resolve(JSON.stringify({ok: false, error: "secrets_not_chosen", words: "Choose that file together with the manifest."}));
            fixture.linkedServices.push({id: "lago", label: "Lago", url: "http://127.0.0.1:3020"});
            return Promise.resolve(JSON.stringify({...view(), imported: {linked: ["lago", "metabase"], connections: [{provider: "lago", connected: true, detail: "Connected."}],
              refused: [{id: "postiz", words: "The key POSTIZ_API_KEY is empty in keys.env."}], manifest_deleted: false,
              suite_env: {store_build: true, written: false, path: "", lines: ["REDEVOPS_LLM_BASE_URL=http://127.0.0.1:8000/v1", "REDEVOPS_LLM_API_KEY=<the key you entered for this model in Settings \u203a Models>"],
                          words: "This version of the app (from the Mac App Store) cannot write outside its own folder. Put these lines in model.env."}}}));
          }
          case "suite_env_forget": {
            const a = args.args || {};
            const env = fixture.suiteEnv || {};
            if ("drop_pending" in a) return Promise.resolve(JSON.stringify({ok: false, error: "bad_request", words: "drop_pending is not sent by the launcher."}));
            const drop = Array.isArray(a.drop_paths) ? a.drop_paths : null;   // only the paths it is given; any other stays tracked
            const was = env.pending || [];
            const pending = drop ? was.filter((p) => !drop.includes(p.path)) : was;
            fixture.suiteEnv = pending.length ? {path: "", targets: [], pending} : {};
            const words = drop ? "The app no longer tracks these copies, and a copy of model.env holding a key may remain at: <b>" + drop.join(", ") + "</b>." +
                                   (pending.length ? " Still tracked, because they were not in the list you confirmed: " + pending.map((p) => p.path).join(", ") + "." : "")
                               : "Forgotten: model.env was deleted. 1 copy could not be reached to be removed.";
            return Promise.resolve(JSON.stringify({...view(), forgotten: {forgotten: true, removed: (env.targets || []).length, pending: pending.length,
              dropped_pending: was.length - pending.length, not_dropped: drop ? pending.map((p) => p.path) : [], words}}));
          }
          default: return Promise.resolve(JSON.stringify({ok: false, error: "bad_request", words: "Unknown."}));
        }
      }
      case "linked_urls_status":
        if (window.__holdProbe) return new Promise((resolve) => { (window.__held = window.__held || []).push({urls: args.urls, resolve}); });
        return Promise.resolve(JSON.stringify(args.urls.map((u) => ({url: u, ...((fixture.urlStatus || {})[u] || {state: "up", text: "Running."})}))));
      case "linked_url_open": return Promise.resolve("confirmed");
      case "model_list": {
        if (/^https:/.test(args.url) && args.url.indexOf("outside-list") >= 0 && !args.allowExternal) return Promise.resolve(JSON.stringify({ok: false,
          error: "external_not_allowed", words: "That address is outside your trust boundary: what you authorize would leave this computer's network. Confirm that you want this explicitly."}));
        window.__keysSent = (window.__keysSent || 0) + (args.key ? 1 : 0);
        return Promise.resolve(JSON.stringify({ok: true, models: ["gpt-x", {id: "gpt-y"}, "<b>z</b>"], words: "The server lists 3 models."}));
      }
      case "about_info":
        if (mode === "missing") return Promise.reject("ABOUT_RECORD_MISSING: The build record (Licenses/about.json) is not part of this build.");
        if (mode === "malformed") return Promise.resolve("{not json");
        if (mode === "schema") return Promise.resolve('{"schema":"other/1"}');
        return Promise.resolve(fixture.record);
      case "about_text":
        if (Object.prototype.hasOwnProperty.call(fixture.texts, args.slug)) return Promise.resolve(fixture.texts[args.slug]);
        return Promise.reject("ABOUT_UNKNOWN_FILE: That file is not one of the files this view can show.");
      default: return Promise.reject("unknown command " + name);
    }
  }}};
})();
"""


# The folders the stub lists in the mas flavour: one readable, one whose bookmark no longer resolves, one with markup in its name, one whose
# access is held but whose permissions were taken away (chmod 000), and one whose state word the page does not know.
FOLDERS = [
    {"id": "0123456789ab", "path": "/Users/example/Documents/Policies", "state": "ok"},
    {"id": "abcdef012345", "path": "/Volumes/Archive/2025", "state": "unavailable"},
    {"id": "fedcba987654", "path": "/Users/example/<img src=x onerror=window.__pwn=1>", "state": "ok"},
    {"id": "0a1b2c3d4e5f", "path": "/Users/example/Documents/Locked", "state": "unreadable"},
    {"id": "5f4e3d2c1b0a", "path": "/Users/example/Documents/Odd", "state": "<b>ok</b>"},
]
# The Model view's starting state in the stub: one allowed address whose name carries markup (it must be shown as text), and one
# model server found on this Mac.
MODEL_ENDPOINTS = [{"id": "me_0123456789", "url": "http://127.0.0.1:8000/<img src=x onerror=window.__pwn=2>", "model": "m1", "boundary": "inside",
                    "categories": ["question"], "key_env": "", "key_stored": False}]
MODEL_FOUND = [{"server": "Ollama", "url": "http://127.0.0.1:11434", "models": ["llama3.2:latest", "qwen3:8b"], "authorized": []}]

# The connections the stub's `config` answers list: one business app (an address and a key) and one linked suite service.
CONNECTIONS = [{"provider": "example_crm", "display_name": "Example CRM", "used_for": "Customers and deals.", "state": "NOT_CONNECTED",
                "health": "mut", "verified": "", "credential_fields": [
                    {"name": "base_url", "label": "Address", "secret": False, "optional": False, "example": "https://crm.example.invalid"},
                    {"name": "api_key", "label": "API key", "secret": True, "optional": False, "example": ""}]}]
# The suite services: one the person linked, and the console and a domain suite from the imported manifest (with their health paths);
# the stub answers the suite's status as "not reachable", with markup that must be shown as text.
LINKED_SERVICES = [{"id": "suite-crm", "label": "Suite CRM", "url": "https://crm.example.invalid", "source": "person"},
                   {"id": "projects", "label": "Projects", "url": "http://192.0.2.10:8090", "kind": "console", "health": "/healthz", "source": "manifest"},
                   {"id": "suite-revenue", "label": "Revenue suite", "url": "http://192.0.2.10:8301", "kind": "suite", "health": "/health",
                    "source": "manifest"}]
URL_STATUS = {"http://192.0.2.10:8301": {"state": "down", "text": "Not reachable: <b>nothing</b> is listening there."}}
# The imported suite, as the configuration reports it (text only), and its model.env: one copy kept up to date, one that could not be removed.
SUITE = {"folder": "/Users/example/agentic-os/deploy/apps", "state_dir": "/Users/example/agentic-os/deploy/apps/.suite/rails-suite",
         "compose_project": "rails-suite", "profiles": ["workflows"], "generated_at": "2026-12-18T12:00:00Z", "imported_at": 1.8e9}
SUITE_ENV = {"path": "/Users/example/agentic-os/deploy/apps/.suite/rails-suite/model.env",
             "targets": ["/Users/example/agentic-os/deploy/apps/.suite/rails-suite/model.env"],
             "pending": [{"path": "/Volumes/Gone/suite/model.env", "since": 1.8e9,
                          "why": "The suite folder at /Volumes/Gone/suite is gone. If you reset the suite, nothing is left to remove: forget it here <b>(forget)</b>."}]}
# After a forget: no copy kept up to date, one still waiting for removal.
SUITE_ENV_WAITING = {"path": "", "targets": [], "pending": SUITE_ENV["pending"]}

# What the Store build's launcher answers to `store_identity` (its own Info.plist), in the stub.
STORE_IDENTITY = {"bundle_identifier": "io.redevops.agentic-apps.r0prime.mas", "version": "1.0", "build": "3"}


def _stub(mode: str = "ok", record_override=None, flavour: str = "default", choose_fails: bool = False, store_identity=None,
          agent_port_held: bool = True, config_mode: str = "ok", suite=None, suite_env=None, apps_unavailable: str = "",
          apps_fail: str = "", apps_list_delay_ms: int = 0, open_ui=None, open_ui_delay_ms: int = 0, signin_requests=None,
          agent_file_setup: bool = False, model_endpoints=None, model_view=None, model_kept_key: bool = False) -> str:
    record = (FIXTURE / "about.json").read_text(encoding="utf-8")
    if record_override is not None:
        rec = json.loads(record)
        record_override(rec)
        record = json.dumps(rec)
    texts = {p.name: p.read_text(encoding="utf-8") for p in FIXTURE.iterdir() if p.name != "about.json"}
    return STUB % {"fixture": json.dumps({"mode": mode, "record": record, "texts": texts, "flavour": flavour,
                                          "suite": SUITE if suite is None else suite, "suiteEnv": {} if suite_env is None else suite_env,
                                          "urlStatus": URL_STATUS,
                                          "folders": json.loads(json.dumps(FOLDERS)), "chooseFails": choose_fails,
                                          "modelEndpoints": json.loads(json.dumps(MODEL_ENDPOINTS if model_endpoints is None else model_endpoints)),
                                          "modelView": model_view or {}, "modelFound": json.loads(json.dumps(MODEL_FOUND)),
                                          "storeIdentity": STORE_IDENTITY if store_identity is None else store_identity,
                                          "agentPortHeld": agent_port_held, "configMode": config_mode,
                                          "connections": json.loads(json.dumps(CONNECTIONS)),
                                          "linkedServices": json.loads(json.dumps(LINKED_SERVICES)),
                                          "appsUnavailable": apps_unavailable, "appsFail": apps_fail,
                                          "appsListDelayMs": apps_list_delay_ms,
                                          "openUi": None if open_ui is None else json.dumps(open_ui),
                                          "openUiDelayMs": open_ui_delay_ms, "signinRequests": signin_requests or {"codes": [], "contested": False},
                                          "agentFileSetup": agent_file_setup, "modelKeptKey": model_kept_key})}


@pytest.fixture(scope="module")
def browser():
    try:
        pw = sync_api.sync_playwright().start()
        b = pw.chromium.launch()
    except Exception as e:  # no Chromium in this environment
        pytest.skip(f"headless Chromium unavailable: {e}")
    yield b
    b.close()
    pw.stop()


@pytest.fixture(params=["configured", "tauri-effective"])
def served(request):
    """The launcher page on server A with the CSP header; server B is 'another origin' that must see nothing."""
    csp = CSP if request.param == "configured" else _tauri_effective_csp()
    a = _Server(UI, {"Content-Security-Policy": csp, "X-Content-Type-Options": NOSNIFF}, {"/__probe.js": PROBE.encode()})
    other = _Server(UI, {})
    yield a, other
    a.close()
    other.close()


def _open(browser, served, stub, viewport=(560, 640), scheme="light"):
    a, other = served
    ctx = browser.new_context(viewport={"width": viewport[0], "height": viewport[1]}, color_scheme=scheme)
    ctx.add_init_script(stub)
    page = ctx.new_page()
    problems: list[str] = []
    requested: list[str] = []
    page.on("console", lambda m: problems.append(f"{m.type}: {m.text}") if m.type in ("error", "warning") else None)
    page.on("pageerror", lambda e: problems.append(f"pageerror: {e}"))
    page.on("request", lambda r: requested.append(r.url))
    page.goto(a.base + "/index.html")
    page.wait_for_load_state("load")
    return ctx, page, problems, requested


def _wait(page, fn: str, arg=None, timeout: float = 8.0):
    """Poll `fn` (a JS function source) with page.evaluate. page.wait_for_function would eval its predicate, which the page CSP blocks."""
    import time

    end = time.time() + timeout
    while time.time() < end:
        if page.evaluate(fn, arg):
            return
        page.wait_for_timeout(50)
    raise AssertionError(f"timed out waiting for {fn} ({arg!r})")


def _viol(page):
    return page.evaluate("window.__viol")


def _calls(page):
    return [c["name"] for c in page.evaluate("window.__calls")]


def _focus_by_tab(page, element_id: str, limit: int = 40):
    for _ in range(limit):
        page.keyboard.press("Tab")
        if page.evaluate("document.activeElement && document.activeElement.id") == element_id:
            return
    raise AssertionError(f"{element_id} is not reachable with Tab")


def test_the_response_carries_the_csp_header_exactly(browser, served):
    a, _ = served
    ctx = browser.new_context()
    r = ctx.request.get(a.base + "/index.html")
    assert r.headers["content-security-policy"].startswith(CSP.split("script-src")[0])
    assert r.headers["x-content-type-options"] == "nosniff"
    ctx.close()


def test_page_loads_styled_with_no_violation_and_no_external_request(browser, served):
    a, other = served
    ctx, page, problems, requested = _open(browser, served, _stub())
    assert page.title() == "Agentic Apps R0-prime"
    assert page.locator("h1").inner_text() == "Agentic Apps R0-prime"
    assert "Private candidate, release line r0-prime." in page.locator("#release-line").inner_text()
    assert "no Docker required" in page.locator("#tagline").inner_text()
    assert "ReDevOps" not in page.content()
    assert page.evaluate("getComputedStyle(document.body).padding") == "24px"   # app.css was applied (style-src 'self')
    assert page.evaluate("typeof window.__calls") == "object" and "docker_available" in _calls(page)
    assert _viol(page) == [] and problems == []
    assert all(u.startswith(a.base) or u.startswith("data:") for u in requested), requested
    assert other.hits == []
    ctx.close()


LINK = "http://127.0.0.1:55555/"


@pytest.mark.parametrize("answer,said", [
    ({"opened": "failed", "detail": "the desktop could not open it (exit status 4)", "link": LINK},
     "your browser could not be opened: the desktop could not open it (exit status 4)."),
    ({"opened": "started", "detail": "", "link": LINK}, "Your browser was asked to open it, but did not confirm."),
    ({"opened": "failed", "detail": "no browser", "link": LINK, "revoke_failed": True},
     "The app could not cancel the link it tried to open. If a sign-in request appears that you did not make, press “Deny all waiting”."),
])
def test_snap_b1_start_and_open_never_claims_an_open_the_opener_did_not_report(browser, served, answer, said):
    """SNAP-B1: "opened in your browser" only when open_ui says the opener confirmed it; otherwise the reason and the app's plain
    address to open by hand, whose page the person then signs in by typing its code here (4.3); and, when the failed open's
    transaction could not be revoked, a word about that."""
    ctx, page, problems, _ = _open(browser, served, _stub(open_ui=answer))
    assert page.locator("#signin-link").is_hidden()
    page.click("#start")
    _wait(page, "(t) => document.getElementById('out').textContent.includes(t)", said)
    out = page.locator("#out").inner_text()
    assert "opened in your browser" not in out and "then type the code it shows into this window." in out
    assert ("could not cancel the link" in out) is bool(answer.get("revoke_failed"))
    assert page.locator("#signin-link").is_visible() and page.locator("#signin-link-url").input_value() == LINK
    page.click("#start")                                                     # a new attempt clears the old link first
    _wait(page, "(t) => document.getElementById('signin-link-url').value === t", LINK)
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_a_late_open_answer_never_overwrites_stopped_and_a_double_click_opens_once(browser, served):
    """Review of #1246: Stop during an open wins (the late answer of the open is dropped, the window keeps "Stopped." and shows
    no link); a double click on Start & open starts and opens once."""
    answer = {"opened": "failed", "detail": "the desktop could not open it (exit status 4)", "link": LINK}
    ctx, page, problems, _ = _open(browser, served, _stub(open_ui=answer, open_ui_delay_ms=600))
    page.evaluate("window.__calls.length = 0")
    page.dblclick("#start")
    _wait(page, "(t) => document.getElementById('out').textContent.includes(t)", "Opening your browser")
    page.click("#stop")
    _wait(page, "(t) => document.getElementById('out').textContent === t", "Stopped.")
    page.wait_for_timeout(900)                                                # the open's answer arrives now, and is dropped
    assert page.locator("#out").inner_text() == "Stopped."
    assert page.locator("#signin-link").is_hidden() and page.locator("#signin-link-url").input_value() == ""
    calls = _calls(page)
    assert calls.count("start_native") == 1 and calls.count("open_ui") == 1, calls
    assert problems == []
    ctx.close()


def test_waiting_sign_in_requests_are_counted_never_shown_and_approved_by_the_code_the_person_types(browser, served):
    """docs/LOCAL_API_SECURITY.md 4.3: the window says how many pages wait and never shows their codes (so nobody else's request
    can be put in front of the person to approve); the person types the code their own page shows; Deny all clears the rest."""
    waiting = {"codes": ["ABC-DEF", "XYZ-234"], "contested": True}
    ctx, page, problems, _ = _open(browser, served, _stub(signin_requests=waiting))
    assert page.locator("#signin-requests").is_hidden()                   # nothing runs yet: nothing is asked for
    page.click("#start")
    _wait(page, "() => !document.getElementById('signin-requests').hidden")
    text = page.locator("#signin-requests").inner_text()
    assert "2 browser pages are waiting to be signed in." in text and "one of them is not yours" in text
    assert "ABC-DEF" not in text and "XYZ-234" not in text                 # codes are never shown here
    assert "at http://127.0.0.1:55555 (type only a code from a page at exactly this address)" in text   # re-review N2: the exact origin
    page.fill("#signin-code", "abc def0")                                    # not a code: refused here, nothing is sent
    page.click("#signin-approve")
    _wait(page, "() => document.getElementById('signin-requests-msg').textContent.includes('not a sign-in code')")
    assert page.evaluate("window.__decisions.length") == 0
    page.fill("#signin-code", "zzz-999")                                     # a code no page shows: nothing is signed in
    page.press("#signin-code", "Enter")
    _wait(page, "() => window.__decisions.length === 1")
    assert page.evaluate("window.__decisions[0]") == {"code": "ZZZ-999", "approve": True}
    _wait(page, "() => document.getElementById('signin-requests-msg').textContent.includes('No waiting page shows ZZZ-999')")
    page.fill("#signin-code", " abc def ")                                   # typed loosely, sent canonical
    page.click("#signin-approve")
    _wait(page, "() => window.__decisions.length === 2")
    assert page.evaluate("window.__decisions[1]") == {"code": "ABC-DEF", "approve": True}
    _wait(page, "() => document.getElementById('signin-requests-msg').textContent.includes('Signed in: the page that shows ABC-DEF')")
    assert page.locator("#signin-code").input_value() == ""
    _wait(page, "() => document.getElementById('signin-requests-count').textContent.startsWith('1 browser page is waiting')")
    page.click("#signin-deny-all")
    _wait(page, "() => window.__decisions.length === 3")
    assert page.evaluate("window.__decisions[2]") == {"code": "*", "approve": False}
    _wait(page, "() => document.getElementById('signin-requests-msg').textContent === 'Denied 1 waiting request.'")
    polls = page.evaluate("window.__polls")
    assert polls >= 1
    page.click("#stop")                                                        # stopped: no more asking
    _wait(page, "(t) => document.getElementById('out').textContent === t", "Stopped.")
    after = page.evaluate("window.__polls")
    page.wait_for_timeout(2500)
    assert page.evaluate("window.__polls") == after
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_snap_b1_a_confirmed_open_shows_no_link_but_offers_one(browser, served):
    ctx, page, problems, _ = _open(browser, served, _stub())
    assert page.locator("#signin-link-get").is_hidden()                     # nothing runs yet: nothing to sign in to
    page.click("#start")
    _wait(page, "(t) => document.getElementById('out').textContent.includes(t)", "opened in your browser.")
    assert page.locator("#signin-link").is_hidden() and page.locator("#signin-link-url").input_value() == ""
    # the fallback is always offered after a start: a browser can fail to show a page the opener handed over
    page.evaluate("window.__calls.length = 0")
    page.click("#signin-link-get")
    _wait(page, "() => document.getElementById('signin-link-url').value === 'http://127.0.0.1:55555/'")
    assert _calls(page) == ["open_ui"] and page.evaluate("window.__calls[0].args") == {"linkOnly": True}
    assert page.locator("#signin-link").is_visible()
    page.click("#stop")                                                      # stopped: the link and the offer go away
    _wait(page, "() => document.getElementById('signin-link').hidden && document.getElementById('signin-link-get').hidden")
    assert page.locator("#signin-link-url").input_value() == ""
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_the_six_buttons_call_the_stub_and_show_the_status_text(browser, served):
    ctx, page, problems, _ = _open(browser, served, _stub())
    _wait(page, "() => !document.getElementById('advanced').hidden")        # docker_available -> true in the stub
    steps = [
        ("check", ["device_report"], "device report: ok"),
        ("start", ["start_native", "open_ui", "legacy_service_warning"], "Running at http://127.0.0.1:55555/"),
        ("stop", ["stop_native"], "Stopped."),
        ("docker-up", ["advanced_docker_up"], "containers up"),
        ("docker-down", ["advanced_docker_down"], "containers down"),
        ("docker-purge", ["advanced_docker_purge"], "containers purged"),
    ]
    for bid, commands, text in steps:
        page.evaluate("window.__calls.length = 0")
        page.click("#" + bid)
        if bid == "docker-purge":
            assert _calls(page) == [], "the first click only arms the button"
            _purge_ready(page)
            page.click("#" + bid)                                            # the second, deliberate click confirms
        _wait(page, "(t) => document.getElementById('out').textContent.includes(t)", text)
        assert _calls(page) == commands, (bid, _calls(page))
    assert _viol(page) == [] and problems == []
    ctx.close()


# The words main.rs returns for a packaged build (APPS_NOT_IN_THIS_BUILD); the Rust test pins them on that side.
PACKAGED_APPS_WORDS = ("This version of the app does not start the business apps itself. To run them, start the community suite with "
                       "Docker in a terminal, as described under Suite services below; this window then shows their status and opens them.")


def test_a_packaged_build_explains_the_apps_screen_and_offers_no_dead_apply(browser, served):
    """Linux audit M2 / B4-04: on the deb, AppImage, DMG and Windows builds the Apps screen shows no developer message and no
    checkbox; it says what to do, and Apply is disabled with that reason (aria-describedby), never a button that does nothing."""
    ctx, page, problems, _ = _open(browser, served, _stub(apps_unavailable=PACKAGED_APPS_WORDS))
    _wait(page, "() => !document.getElementById('advanced').hidden")
    page.evaluate("window.__calls.length = 0")
    page.click("#open-apps")
    _wait(page, "() => !document.getElementById('apps-unavailable').hidden")
    assert page.locator("#apps-unavailable").inner_text() == PACKAGED_APPS_WORDS
    assert page.locator("#apps-apply").is_disabled()
    assert page.get_attribute("#apps-apply", "aria-describedby") == "apps-unavailable"
    assert page.locator("#apps-list .app-row").count() == 0 and page.locator("#apps-private-note").is_hidden()
    assert page.locator("#apps-error").is_hidden()
    _wait(page, "() => document.getElementById('suite-how').textContent.length > 0")
    assert "Apply, above" not in page.locator("#suite-how").inner_text()
    assert "apps_status" not in _calls(page) and "apply_selected_apps" not in _calls(page)
    text = page.locator("#view-apps").inner_text()
    for dev in ("RDO_", "SNAP", "(dev)", "compose.yml"):
        assert dev not in text, dev
    assert _viol(page) == [] and problems == []
    ctx.close()


@pytest.mark.parametrize("fail", ["list", "status"])
def test_apply_is_never_live_while_the_apps_list_is_loading_or_after_it_failed(browser, served, fail):
    """M2 review: Apply is disabled before the list has loaded and stays disabled when the list or the running state could not be
    read; the error is shown instead. A click on it can never be a silent no-op or an apply of an empty selection."""
    ctx, page, problems, _ = _open(browser, served, _stub(apps_fail=fail))
    assert page.locator("#apps-apply").is_disabled()                           # disabled in the page before any listing
    _wait(page, "() => !document.getElementById('advanced').hidden")
    page.evaluate("window.__calls.length = 0")
    page.click("#open-apps")
    _wait(page, "() => !document.getElementById('apps-error').hidden")
    assert page.locator("#apps-apply").is_disabled()
    assert page.locator("#apps-list .app-row").count() == 0
    assert "apply_selected_apps" not in _calls(page)
    assert problems == []
    ctx.close()


def test_a_late_apps_list_still_tells_the_suite_text_that_apply_works(browser, served):
    """M2 review: the suite text mentions Apply only where it can run; when the connections answer before the apps list, the text is
    re-rendered once the list says Apply is available, and Apply ends up enabled."""
    ctx, page, problems, _ = _open(browser, served, _stub(apps_list_delay_ms=400))
    _wait(page, "() => !document.getElementById('advanced').hidden")
    page.click("#open-apps")
    _wait(page, "() => document.getElementById('suite-how').textContent.length > 0")
    assert page.locator("#apps-apply").is_disabled()                           # still loading
    _wait(page, "() => document.querySelectorAll('#apps-list .app-row').length === 2")
    _wait(page, "() => document.getElementById('suite-how').textContent.includes('Apply, above')")
    assert page.locator("#apps-apply").is_enabled()
    assert problems == []
    ctx.close()


def test_the_apps_screen_lists_apps_and_applies_the_checked_ones(browser, served):
    ctx, page, problems, _ = _open(browser, served, _stub())
    _wait(page, "() => !document.getElementById('advanced').hidden")        # docker_available -> true in the stub
    page.evaluate("window.__calls.length = 0")
    page.click("#open-apps")
    _wait(page, "() => !document.getElementById('view-apps').hidden")
    assert "Agentic Apps R0-prime does not have a ticket" not in page.content()  # sanity: real page, not a blank one
    _wait(page, "() => document.querySelectorAll('#apps-list .app-row').length === 2")   # the 2 apps the stub returns
    _wait(page, "() => document.querySelectorAll('#conn-services .conn-row').length === 3")
    # the Docker part, then the connections (config status, then the status of every service it lists; no fixed list of the launcher's)
    assert _calls(page) == ["list_installable_apps", "config_action", "apps_status", "linked_urls_status"]
    assert page.locator("#apps-list").inner_text().count("Tested against") == 2

    page.check("#app-revenue")
    page.evaluate("window.__calls.length = 0")
    page.click("#apps-apply")
    _wait(page, "(t) => document.getElementById('apps-status').textContent.includes(t)", "Applied.")
    calls = page.evaluate("window.__calls")
    assert [c["name"] for c in calls] == ["apply_selected_apps"]
    assert calls[0]["args"] == {"profiles": ["revenue"]}

    page.click("#apps-back")
    _wait(page, "() => document.getElementById('view-apps').hidden")
    assert page.evaluate("document.activeElement.id") == "open-apps"
    assert _viol(page) == [] and problems == []
    ctx.close()


# ---------------------------------------------------------------------------------- two-step purge (no native dialog)
def _purge_page(browser, served, viewport=(560, 640)):
    stub = _stub() + """
    window.__dialogs = [];
    for (const n of ["confirm", "alert", "prompt"]) window[n] = (...a) => { window.__dialogs.push(n); return n === "confirm" ? false : null; };
    """
    ctx, page, problems, _ = _open(browser, served, stub, viewport=viewport)
    _wait(page, "() => !document.getElementById('advanced').hidden")
    return ctx, page, problems


def _purge_runs(page):
    return [n for n in _calls(page) if n == "advanced_docker_purge"]


WAIT_LABEL = "Armed: confirm available in a moment"
READY_LABEL = "Click again to confirm: remove container data"


def _purge_ready(page):
    """Wait (real time, at most 3 s) until the armed button accepts the confirming activation."""
    _wait(page, "() => document.getElementById('docker-purge').textContent.startsWith('Click again')", timeout=3.0)
    assert page.get_attribute("#docker-purge", "aria-disabled") in (None, "false")


def test_one_click_on_remove_container_data_never_runs_it_it_arms_with_visible_text_and_a_live_message(browser, served):
    ctx, page, problems = _purge_page(browser, served)
    page.click("#docker-purge")
    page.wait_for_timeout(200)
    assert _purge_runs(page) == []
    assert page.locator("#docker-purge").inner_text() == WAIT_LABEL and page.get_attribute("#docker-purge", "aria-disabled") == "true"
    assert "armed" in page.get_attribute("#docker-purge", "class")
    msg = page.locator("#purge-msg")
    assert "Not removed yet" in msg.inner_text() and msg.get_attribute("role") == "status" and msg.get_attribute("aria-live") == "polite"
    assert page.evaluate("window.__dialogs") == [], "no native dialog is used"
    _purge_ready(page)
    assert page.locator("#docker-purge").inner_text() == READY_LABEL and "Not removed yet" in msg.inner_text() and "armed" in page.get_attribute("#docker-purge", "class")
    page.click("#docker-purge")                                              # the confirming click, after the delay
    _wait(page, "() => document.getElementById('out').textContent.includes('containers purged')")
    assert _purge_runs(page) == ["advanced_docker_purge"]
    assert page.locator("#docker-purge").inner_text() == "Remove container data" and "armed" not in page.get_attribute("#docker-purge", "class")
    # and it is armed again from scratch: another single click does not run it a second time
    page.click("#docker-purge")
    page.wait_for_timeout(200)
    assert _purge_runs(page) == ["advanced_docker_purge"]
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_the_purge_is_operable_from_the_keyboard_and_focus_stays_on_the_button(browser, served):
    ctx, page, problems = _purge_page(browser, served)
    page.focus("#docker-purge")
    page.keyboard.press("Enter")
    assert page.evaluate("document.activeElement.id") == "docker-purge" and _purge_runs(page) == []
    assert page.locator("#docker-purge").inner_text() == WAIT_LABEL
    _purge_ready(page)
    assert page.evaluate("document.activeElement.id") == "docker-purge", "the control keeps keyboard focus while it waits"
    page.keyboard.press("Space")                                              # the confirming activation
    _wait(page, "() => document.getElementById('out').textContent.includes('containers purged')")
    assert _purge_runs(page) == ["advanced_docker_purge"] and page.evaluate("document.activeElement.id") == "docker-purge"
    ctx.close()


@pytest.mark.parametrize("how", ["escape", "blur", "other-button", "timeout", "about"])
def test_an_armed_purge_disarms_and_nothing_runs(browser, served, how):
    ctx, page, problems = _purge_page(browser, served)
    if how == "timeout":
        page.clock.install()
    page.focus("#docker-purge")
    page.keyboard.press("Enter")
    assert page.locator("#docker-purge").inner_text() in (WAIT_LABEL, READY_LABEL)
    if how == "escape":
        page.keyboard.press("Escape")
    elif how == "blur":
        page.keyboard.press("Tab")
    elif how == "other-button":
        page.click("#docker-down")
    elif how == "about":
        page.click("#open-about")
    else:
        page.clock.fast_forward(8100)
    page.wait_for_timeout(100)
    assert page.locator("#docker-purge").inner_text() == "Remove container data"
    assert "armed" not in page.get_attribute("#docker-purge", "class")
    if how not in ("about",):
        assert "Cancelled. Nothing was removed." in page.locator("#purge-msg").inner_text() or how == "other-button"
    if how != "about":
        page.click("#docker-purge")                                           # a later single click only arms again
        page.wait_for_timeout(100)
    assert _purge_runs(page) == []
    ctx.close()


def test_a_stub_failure_is_shown_not_swallowed(browser, served):
    ctx, page, problems, _ = _open(browser, served, _stub().replace('case "device_report": return Promise.resolve("device report: ok");', 'case "device_report": return Promise.reject("boom");'))
    page.click("#check")
    _wait(page, "() => document.getElementById('out').textContent.startsWith('Error:')")
    assert "boom" in page.locator("#out").inner_text()
    ctx.close()


def test_injection_and_exfiltration_attempts_are_blocked_and_nothing_reaches_another_origin(browser, served):
    a, other = served
    ctx, page, problems, _ = _open(browser, served, _stub())
    assert _viol(page) == []
    result = page.evaluate(
        """async (otherBase) => {
          const r = {};
          window.__pwn = 0;
          // 1. inline script element
          const s = document.createElement("script"); s.textContent = "window.__pwn = 1"; document.body.append(s);
          // 2. inline event handler attribute
          const b = document.createElement("button"); b.id = "evil"; b.setAttribute("onclick", "window.__pwn = 2"); b.textContent = "x"; document.body.append(b); b.click();
          // 3. eval / Function / string timers: see PROBE (run as an external script below)
          const probe = document.createElement("script"); probe.src = "/__probe.js"; document.body.append(probe);
          // 4. inline style attribute
          const p = document.createElement("p"); p.id = "styled"; p.setAttribute("style", "color: rgb(1, 2, 3)"); p.textContent = "y"; document.body.append(p);
          r.styledColor = getComputedStyle(p).color;
          // 5. javascript: URL
          const a = document.createElement("a"); a.href = "javascript:window.__pwn = 4"; document.body.append(a); a.click();
          // 6. requests to another origin: fetch, image, script, stylesheet, iframe, form, base
          try { await fetch(otherBase + "/index.html"); r.fetch = "allowed"; } catch (e) { r.fetch = "blocked"; }
          for (const [tag, attr, url] of [["img", "src", otherBase + "/x.png"], ["script", "src", otherBase + "/app.js"], ["iframe", "src", otherBase + "/index.html"]]) {
            const el = document.createElement(tag); el[attr] = url; document.body.append(el);
          }
          const l = document.createElement("link"); l.rel = "stylesheet"; l.href = otherBase + "/app.css"; document.head.append(l);
          const f = document.createElement("form"); f.action = otherBase + "/post"; f.method = "post"; document.body.append(f); f.requestSubmit?.call(f);
          const base = document.createElement("base"); base.href = otherBase + "/"; document.head.append(base);
          r.baseHref = document.baseURI;
          await new Promise((res) => setTimeout(res, 600));
          r.pwn = window.__pwn;
          r.probe = window.__probe;
          return r;
        }""",
        other.base,
    )
    assert result["pwn"] == 0, result
    assert result["probe"]["eval"] == "EvalError" and result["probe"]["fn"] == "EvalError", result
    assert result["styledColor"] != "rgb(1, 2, 3)", result
    assert result["fetch"] == "blocked", result
    assert not result["baseHref"].startswith(other.base), result
    directives = {v["effective"] for v in _viol(page)}
    assert {"script-src-elem", "script-src-attr", "style-src-attr", "connect-src", "img-src", "frame-src", "style-src-elem", "form-action", "base-uri"} <= directives, directives
    assert other.hits == [], other.hits                                   # nothing left the page's origin
    ctx.close()


def test_ipc_scheme_and_ipc_localhost_are_admitted_by_connect_src(browser, served):
    ctx, page, problems, _ = _open(browser, served, _stub())
    page.evaluate(
        """async () => { for (const u of ["ipc://localhost/start_native", "http://ipc.localhost/start_native"]) {
             try { await fetch(u, {method: "POST", body: "{}"}); } catch (e) {} } }"""
    )
    assert [v for v in _viol(page) if v["effective"] == "connect-src"] == []     # a network failure, not a CSP block
    ctx.close()


def test_the_page_cannot_be_framed_by_another_origin(browser, served):
    a, other = served
    host = Path(os.environ.get("TMPDIR", "/tmp")) / f"rdo-host-{os.getpid()}"
    host.mkdir(exist_ok=True)
    (host / "host.html").write_text(f'<!doctype html><iframe id="f" src="{a.base}/index.html"></iframe>', encoding="utf-8")
    hs = _Server(host, {})
    try:
        ctx = browser.new_context()
        page = ctx.new_page()
        page.goto(hs.base + "/host.html")
        page.wait_for_timeout(800)
        frames = [f for f in page.frames if f != page.main_frame]
        assert frames, "the host page has an iframe"
        assert not frames[0].url.startswith(a.base), frames[0].url      # blocked by frame-ancestors 'none' (an error page, not the launcher)
        ctx.close()
    finally:
        hs.close()
        (host / "host.html").unlink()
        host.rmdir()


# --------------------------------------------------------------------------------------- About / Legal
def test_about_legal_works_from_the_keyboard_and_shows_the_record_as_text(browser, served):
    a, other = served
    ctx, page, problems, requested = _open(browser, served, _stub())
    _wait(page, "() => window.__calls.length >= 1")
    _focus_by_tab(page, "open-about")
    page.keyboard.press("Enter")
    page.wait_for_selector("#about-body h3")
    assert page.evaluate("document.activeElement.id") == "about-title" or page.evaluate("document.activeElement.id") == ""   # focus moved into the view
    assert page.locator("#view-main").is_hidden() and page.locator("#view-about").is_visible()
    body = page.locator("#about-body").inner_text()
    assert "Agentic Apps R0-prime" in body and "0.1.1" in body and "r0-prime" in body and "Private candidate" in body
    assert _facts(page)["Build"] == "Private candidate"                  # the record has no release_state: a private candidate
    # legal slots: placeholders only, with the decision they wait for; nothing that implies clearance
    for marker in ("Legal text pending decision D-LIC-1. This is a private candidate; nothing here is a legal statement or clearance.",
                   "Legal text pending decision D-LIC-10.", "Legal text pending decision D-LIC-5."):
        assert marker in body, marker                                    # the record's own text, verbatim
    assert "Source access for this build is not published yet (private candidate)." in body
    low = (body + page.locator("#about-private-note").inner_text()).lower()
    for word in ("cleared", "compliant", "approved by counsel", "certified", "open source", "tamper-proof"):
        assert word not in low, word
    note = page.locator("#about-private-note").inner_text()
    assert note.startswith("Private candidate.") and "state of each legal slot" in note and "placeholder" not in note.lower()
    # every slot shows its own state tag and its accessible name includes the state
    assert page.locator(".slot .slot-tag").count() == 5
    assert page.locator(".slot.pending").count() == 5
    assert page.get_attribute(".slot >> nth=0", "aria-label") == "LEGAL.COPYRIGHT_LINE: Pending a decision"
    # the licence file list and the notices component list
    assert page.locator("ul[aria-label='Licence files'] li").count() == 5
    assert page.locator("ul[aria-label='Third-party components'] li").count() == 5          # 4 components + 1 reference notice
    assert "Licence text not found in this build" in body and "libyaml" in body
    assert "4 components listed" in body and "not verified" in body
    # keyboard: Tab to the "View LICENSE" button, Enter opens the viewer with the exact file text
    page.focus("button[aria-label='View LICENSE']")
    page.keyboard.press("Enter")
    page.wait_for_selector("#viewer:not([hidden])")
    assert page.locator("#viewer-text").inner_text() == (FIXTURE / "LICENSE").read_text(encoding="utf-8")
    assert "sha256 " in page.locator("#viewer-note").inner_text()
    assert [c for c in page.evaluate("window.__calls") if c["name"] == "about_text"][-1]["args"] == {"slug": "LICENSE"}
    # Escape closes the viewer and returns focus to the button that opened it; Escape again leaves the About view
    page.keyboard.press("Escape")
    assert page.locator("#viewer").is_hidden()
    assert page.evaluate("document.activeElement.getAttribute('aria-label')") == "View LICENSE"
    page.keyboard.press("Escape")
    assert page.locator("#view-main").is_visible() and page.locator("#view-about").is_hidden()
    assert page.evaluate("document.activeElement.id") == "open-about"
    names = _calls(page)
    assert names.count("about_info") == 1 and set(names) <= {"flavour", "docker_available", "legacy_service_warning", "about_info", "about_text"}
    assert _viol(page) == [] and problems == []
    assert all(u.startswith(a.base) or u.startswith("data:") for u in requested), requested
    assert other.hits == []
    ctx.close()


def _public_record(state: str, mode: str = "distribution"):
    """The fixture record as a release candidate or a release: a distribution record whose every legal text is approved."""
    def change(rec):
        rec["build"]["release_state"], rec["build"]["mode"] = state, mode
        for sid, s in rec["legal"]["slots"].items():
            text = f"Approved fixture text for {sid.split('.')[1].lower()}."
            rec["legal"]["slots"][sid] = {"state": "approved-verified", "tag": "Approved text, signature verified", "decisions": s["decisions"],
                                          "pending": [], "text": text, "text_sha256": hashlib.sha256(text.encode()).hexdigest()}
        rec["source_access"] = {"state": "offer-recorded"}
    return change


@pytest.mark.parametrize("state,label", [("release-candidate", "Release candidate"), ("release", "Release")])
def test_a_public_build_names_its_release_state_and_shows_its_legal_texts_without_the_slot_machinery(browser, served, state, label):
    """Owner decision D1 and B4-02 for the desktop download: the first screen, the About note and the About "Build" value say the record's
    release state; the approved texts are shown under plain headings, as in the Store build, with no slot id, review tag or checking note."""
    ctx, page, problems, _ = _open(browser, served, _stub(record_override=_public_record(state)))
    _wait(page, "(t) => document.getElementById('release-line').textContent === t", f"{label}, release line r0-prime.")
    page.click("#open-about")
    page.wait_for_selector("#about-body dl.facts")
    assert _facts(page)["Build"] == label
    note = page.locator("#about-private-note").inner_text()
    assert note == f"{label}. Licence, warranty and source-code information for this version.", note
    body = page.locator("#about-body").inner_text()
    assert "LEGAL." not in body and "Approved text, signature verified" not in body and "candidate" not in body.lower().replace(label.lower(), "")
    assert page.locator(".slot").count() == 0 and page.locator(".legal-text h3").count() == 5
    assert page.locator(".legal-text h3").first.inner_text() == "Copyright"
    assert _calls(page).count("about_info") == 1
    assert _viol(page) == [] and problems == []
    ctx.close()


@pytest.mark.parametrize("mode,override", [
    ("record claims a release without the gate", lambda rec: rec["build"].update(release_state="release")),
    ("unknown state", lambda rec: rec["build"].update(release_state="Release", mode="distribution")),
    ("missing record", None),
])
def test_a_state_the_record_does_not_support_leaves_the_private_candidate_words(browser, served, mode, override):
    stub = _stub("missing") if override is None else _stub(record_override=override)
    ctx, page, problems, _ = _open(browser, served, stub)
    _wait(page, "() => window.__calls.some((c) => c.name === 'about_info')")
    page.wait_for_timeout(200)
    assert page.locator("#release-line").inner_text() == "Private candidate, release line r0-prime.", mode
    assert page.locator("#about-private-note").text_content().startswith("Private candidate."), mode
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_the_mas_flavour_shows_no_release_state_even_from_a_release_record(browser, served):
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="mas", record_override=_public_record("release")))
    _wait(page, "() => document.title === 'rAIls Apps'")
    page.wait_for_timeout(200)
    assert page.locator("#release-line").count() == 0
    assert page.locator("#about-private-note").inner_text() == "Licence, warranty and source-code information for this version."
    assert "about_info" not in _calls(page)               # the Store build reads its record only when About / Legal is opened, as before
    page.click("#open-about")
    page.wait_for_selector("#about-body dl.facts")
    assert _facts(page)["Build"] == "3"
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_a_component_notice_is_the_slice_of_the_notices_file_given_by_offset_and_length(browser, served):
    ctx, page, problems, _ = _open(browser, served, _stub())
    page.click("#open-about")
    page.wait_for_selector("button[aria-label='View notice for starlette 1.6.0']")
    page.click("button[aria-label='View notice for starlette 1.6.0']")
    page.wait_for_selector("#viewer:not([hidden])")
    notices = (FIXTURE / "THIRD_PARTY_NOTICES.txt").read_bytes()
    rec = json.loads((FIXTURE / "about.json").read_text(encoding="utf-8"))
    c = rec["notices"]["components"][1]
    assert page.locator("#viewer-text").inner_text() == notices[c["offset"] : c["offset"] + c["length"]].decode().strip("\n") or \
        page.locator("#viewer-text").inner_text().strip() == notices[c["offset"] : c["offset"] + c["length"]].decode().strip()
    # the not-found component has a badge and no View button
    assert page.locator("button[aria-label='View notice for redevops-connectors 0.1.0']").count() == 0
    # filter
    page.fill("#comp-filter", "adler")
    _wait(page, "() => document.querySelectorAll(\"ul[aria-label='Third-party components'] li\").length === 1")
    assert _viol(page) == [] and problems == []
    ctx.close()


@pytest.mark.parametrize("mode,needle", [("missing", "ABOUT_RECORD_MISSING"), ("malformed", "not valid JSON"), ("schema", "unsupported schema")])
def test_a_missing_or_bad_record_shows_a_clear_alert_with_try_again(browser, served, mode, needle):
    ctx, page, problems, _ = _open(browser, served, _stub(mode))
    page.click("#open-about")
    page.wait_for_selector("#about-error:not([hidden])")
    assert needle in page.locator("#about-error").inner_text()
    assert page.locator("#about-error").get_attribute("role") == "alert"
    assert page.locator("#about-error button", has_text="Try again").count() == 1
    assert page.locator("#about-body").inner_text() == ""
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_record_values_are_rendered_as_text_never_as_markup(browser, served):
    evil = '<img src=x onerror="window.__pwn=9"><script>window.__pwn=8</script><a href="javascript:window.__pwn=7">x</a>'

    def tamper(rec):
        rec["product"]["name"] = evil
        rec["legal"]["slots"]["LEGAL.COPYRIGHT_LINE"] = {"state": "pending", "tag": "Pending a decision", "text": evil}
        rec["legal"]["slots"]["LEGAL.NO_WARRANTY"]["text"] = evil + "2"
        rec["notices"]["components"][0]["name"] = evil
        rec["source_access"] = {"state": "offer-recorded", "location": "javascript:window.__pwn=6", "commit": evil}
        rec["notices"]["reference_notices"][0]["title"] = evil

    ctx, page, problems, _ = _open(browser, served, _stub(record_override=tamper))
    page.click("#open-about")
    page.wait_for_selector("#about-body h3")
    assert evil in page.locator("#about-body").inner_text()                           # literally, as text
    assert page.locator("#about-body img, #about-body script, #about-body a, #about-body iframe").count() == 0
    assert page.evaluate("window.__pwn || 0") == 0
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_a_slot_with_text_in_the_record_is_shown_verbatim_and_an_unknown_state_fails_safe(browser, served):
    def tweak(rec):
        rec["legal"]["slots"]["LEGAL.COPYRIGHT_LINE"]["text"] = "[PLACEHOLDER VERBATIM FROM THE RECORD]"
        rec["legal"]["slots"]["LEGAL.NO_WARRANTY"] = {"state": "mystery"}
        rec["legal"]["slots"]["LEGAL.SECTION13_NOTICE"] = {"state": "not-applicable", "decisions": ["D-LIC-5"], "pending": [], "text": ""}

    ctx, page, problems, _ = _open(browser, served, _stub(record_override=tweak))
    page.click("#open-about")
    page.wait_for_selector("#about-body h3")
    body = page.locator("#about-body").inner_text()
    assert "[PLACEHOLDER VERBATIM FROM THE RECORD]" in body
    assert "[LEGAL TEXT NOT AVAILABLE IN THIS VIEW]" in body
    assert "LEGAL.SECTION13_NOTICE" not in body                                 # a not-applicable slot is not shown
    ctx.close()


def _all_states(rec):
    mod_ok, draft = "Approved fixture text.", "Draft fixture text."
    prefix = "Unverified draft, not an approved text. This is a private candidate; nothing here is a legal statement or clearance.\n\n"
    s = rec["legal"]["slots"]
    s["LEGAL.COPYRIGHT_LINE"].update(state="approved-verified", tag="Approved text, signature verified", pending=[], text=mod_ok,
                                      text_sha256=hashlib.sha256(mod_ok.encode()).hexdigest())
    s["LEGAL.NO_WARRANTY"].update(state="unverified-draft", tag="Unverified draft, not an approved text", pending=[], text=prefix + draft,
                                   text_sha256=hashlib.sha256(draft.encode()).hexdigest())
    s["LEGAL.SECTION13_NOTICE"].update(state="not-applicable", tag="", pending=[], text="")


def test_slot_states_have_a_visible_text_tag_a_distinct_style_and_an_accessible_name(browser, served):
    ctx, page, problems, _ = _open(browser, served, _stub(record_override=_all_states))
    page.click("#open-about")
    page.wait_for_selector("#about-body h3")
    assert page.locator(".slot").count() == 4                                    # the not-applicable slot is hidden
    assert "LEGAL.SECTION13_NOTICE" not in page.locator("#about-body").inner_text()
    ok = page.locator(".slot.approved-verified")
    dr = page.locator(".slot.unverified-draft")
    pe = page.locator(".slot.pending")
    assert ok.count() == 1 and dr.count() == 1 and pe.count() == 2
    assert ok.locator(".slot-tag").inner_text() == "Approved text, signature verified"
    assert dr.locator(".slot-tag").inner_text() == "Unverified draft, not an approved text"
    assert ok.get_attribute("aria-label") == "LEGAL.COPYRIGHT_LINE: Approved text, signature verified"
    assert dr.get_attribute("aria-label") == "LEGAL.NO_WARRANTY: Unverified draft, not an approved text"
    # the draft's own text carries its label first (inside the record text), verbatim
    assert dr.locator(".slot-text").inner_text().startswith("Unverified draft, not an approved text. This is a private candidate;")
    assert "Draft fixture text." in dr.locator(".slot-text").inner_text()
    # distinct by more than colour: different border style/width, and only the approved one is solid
    style = lambda loc: loc.evaluate("e => { const c = getComputedStyle(e); return [c.borderTopStyle, c.borderTopWidth] }")
    assert style(ok) == ["solid", "2px"] and style(dr) == ["dashed", "3px"] and style(pe.first) == ["dashed", "2px"]
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_an_old_or_unknown_slot_state_is_never_shown_as_legal_text(browser, served):
    def old(rec):
        rec["legal"]["slots"]["LEGAL.COPYRIGHT_LINE"] = {"state": "filled", "text": "SHOULD NOT SHOW AS LEGAL TEXT"}
        rec["legal"]["slots"]["LEGAL.NO_WARRANTY"] = {"state": "placeholder", "text": "ALSO NOT"}

    ctx, page, problems, _ = _open(browser, served, _stub(record_override=old))
    page.click("#open-about")
    page.wait_for_selector("#about-body h3")
    body = page.locator("#about-body").inner_text()
    assert "SHOULD NOT SHOW" not in body and "ALSO NOT" not in body
    assert body.count("[LEGAL TEXT NOT AVAILABLE IN THIS VIEW]") == 2 and body.count("State not recognised") == 2
    ctx.close()


# ------------------------------------------------------------- F-1: the confirming activation is ignored for ~800 ms after arming
def _click_count(page, n, gap_ms=0):
    for _ in range(n):
        page.click("#docker-purge")
        if gap_ms:
            page.wait_for_timeout(gap_ms)


def test_a_double_click_does_not_run_the_purge_and_leaves_it_armed(browser, served):
    ctx, page, problems = _purge_page(browser, served, viewport=(1100, 640))  # wide: the longer armed label must not re-wrap and move the button from under the pointer
    page.dblclick("#docker-purge")
    page.wait_for_timeout(150)
    assert _purge_runs(page) == [], "a double-click must not run the purge"
    assert page.locator("#docker-purge").inner_text() == WAIT_LABEL and "armed" in page.get_attribute("#docker-purge", "class")
    assert "Not removed yet" in page.locator("#purge-msg").inner_text()
    _purge_ready(page)
    page.wait_for_timeout(100)
    assert _purge_runs(page) == [], "the ignored clicks did not become a confirmation later"
    page.click("#docker-purge")                                              # a deliberate click after the delay
    _wait(page, "() => document.getElementById('out').textContent.includes('containers purged')")
    assert _purge_runs(page) == ["advanced_docker_purge"]
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_several_quick_clicks_never_run_the_purge_inside_the_delay(browser, served):
    ctx, page, problems = _purge_page(browser, served)
    page.evaluate("document.getElementById('docker-purge').click(); document.getElementById('docker-purge').click(); document.getElementById('docker-purge').click();")
    page.wait_for_timeout(100)
    assert _purge_runs(page) == []
    ctx.close()


def test_two_quick_enter_presses_do_not_run_the_purge(browser, served):
    ctx, page, problems = _purge_page(browser, served)
    page.focus("#docker-purge")
    page.keyboard.press("Enter")
    page.keyboard.press("Enter")
    page.wait_for_timeout(150)
    assert _purge_runs(page) == [] and page.evaluate("document.activeElement.id") == "docker-purge"
    assert page.locator("#docker-purge").inner_text() == WAIT_LABEL
    page.keyboard.press("Space")
    page.wait_for_timeout(100)
    assert _purge_runs(page) == [], "Space inside the delay is ignored as well"
    _purge_ready(page)
    page.keyboard.press("Enter")                                              # a deliberate Enter after the delay still works
    _wait(page, "() => document.getElementById('out').textContent.includes('containers purged')")
    assert _purge_runs(page) == ["advanced_docker_purge"]
    ctx.close()


def test_a_held_down_enter_key_does_not_confirm_when_the_delay_has_passed(browser, served):
    ctx, page, problems = _purge_page(browser, served)
    page.focus("#docker-purge")
    page.keyboard.down("Enter")                                               # arms
    for _ in range(40):                                                       # auto-repeat for ~1.2 s, i.e. past the delay
        page.keyboard.down("Enter")
        page.wait_for_timeout(30)
    page.keyboard.up("Enter")
    page.wait_for_timeout(100)
    assert _purge_runs(page) == [], "key auto-repeat must not confirm"
    assert page.locator("#docker-purge").inner_text() == READY_LABEL and "armed" in page.get_attribute("#docker-purge", "class")
    page.keyboard.press("Enter")                                              # a fresh, deliberate press does
    _wait(page, "() => document.getElementById('out').textContent.includes('containers purged')")
    assert _purge_runs(page) == ["advanced_docker_purge"]
    ctx.close()


def test_the_delay_is_about_800_ms_and_the_waiting_state_is_announced_and_accessible(browser, served):
    ctx, page, problems = _purge_page(browser, served)
    page.click("#docker-purge")
    t0 = page.evaluate("performance.now()")
    btn = page.locator("#docker-purge")
    assert btn.get_attribute("aria-disabled") == "true" and btn.get_attribute("disabled") is None, "aria-disabled, never the disabled attribute (focus would be lost)"
    assert "available in a moment" in page.locator("#purge-msg").inner_text() and "Not removed yet" in page.locator("#purge-msg").inner_text()
    _purge_ready(page)
    elapsed = page.evaluate("performance.now()") - t0
    assert 650 <= elapsed <= 1500, elapsed
    assert btn.get_attribute("disabled") is None and "Not removed yet" in page.locator("#purge-msg").inner_text()
    ctx.close()


def test_an_early_click_does_not_disarm_and_escape_still_disarms_inside_the_delay(browser, served):
    ctx, page, problems = _purge_page(browser, served, viewport=(1100, 640))  # wide: the longer armed label must not re-wrap and move the button from under the pointer
    page.click("#docker-purge")
    page.evaluate("document.getElementById('docker-purge').click()")         # an early click (Playwright's own second click would take ~0.9 s): ignored, stays armed
    assert page.locator("#docker-purge").inner_text() == WAIT_LABEL
    page.keyboard.press("Escape")
    page.wait_for_timeout(100)
    assert page.locator("#docker-purge").inner_text() == "Remove container data" and page.get_attribute("#docker-purge", "aria-disabled") in (None, "false")
    assert "Cancelled. Nothing was removed." in page.locator("#purge-msg").inner_text()
    page.wait_for_timeout(1000)                                              # the cancelled delay timer must not re-enable anything
    assert page.locator("#docker-purge").inner_text() == "Remove container data" and _purge_runs(page) == []
    page.click("#docker-purge")                                              # re-arming starts a new delay
    page.evaluate("document.getElementById('docker-purge').click()")
    page.wait_for_timeout(100)
    assert _purge_runs(page) == []
    ctx.close()


def test_blur_and_another_click_still_disarm_inside_the_delay(browser, served):
    ctx, page, problems = _purge_page(browser, served)
    page.click("#docker-purge")
    page.click("#docker-down")
    assert page.locator("#docker-purge").inner_text() == "Remove container data"
    page.click("#docker-purge")
    page.keyboard.press("Tab")
    assert page.locator("#docker-purge").inner_text() == "Remove container data"
    page.wait_for_timeout(1000)
    assert _purge_runs(page) == []
    ctx.close()


def test_the_timeout_after_arming_is_still_eight_seconds(browser, served):
    ctx, page, problems = _purge_page(browser, served)
    page.clock.install()
    page.click("#docker-purge")
    page.clock.fast_forward(900)
    assert page.locator("#docker-purge").inner_text() == READY_LABEL
    page.clock.fast_forward(7000)
    assert page.locator("#docker-purge").inner_text() == READY_LABEL, "still armed at ~7.9 s"
    page.clock.fast_forward(300)
    assert page.locator("#docker-purge").inner_text() == "Remove container data" and _purge_runs(page) == []
    ctx.close()


# --------------------------------------------------------------------------------------------- axe
AXE_TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa", "best-practice"]


def _axe_source() -> str:
    p = os.environ.get("RDO_AXE_JS")
    if not p or not Path(p).is_file():
        pytest.skip("set RDO_AXE_JS to axe.min.js (axe-core 4.10.3 or 4.11.3 pass) to run the accessibility checks")
    return Path(p).read_text(encoding="utf-8")


@pytest.mark.parametrize("viewport", [(560, 640), (320, 640)], ids=["560x640", "narrow-320"])
@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("state", ["main", "main-armed-waiting", "main-armed", "about", "about-viewer", "about-error", "about-states", "agents", "agents-connected", "apps", "apps-connect", "apps-env-armed", "model", "mas-main", "mas-apps", "mas-folders", "mas-model"])
def test_axe_has_no_violation_in_the_launcher_page(browser, viewport, scheme, state):
    axe_src = _axe_source()
    a = _Server(UI, {"Content-Security-Policy": CSP, "X-Content-Type-Options": NOSNIFF})
    try:
        mode = "missing" if state == "about-error" else "ok"
        stub = _stub(mode, record_override=_all_states if state == "about-states" else None, flavour="mas" if state.startswith("mas") else "default",
                     suite_env=SUITE_ENV_WAITING if state == "apps-env-armed" else SUITE_ENV if state == "mas-apps" else None)
        ctx, page, problems, _ = _open(browser, (a, a), stub, viewport=viewport, scheme=scheme)
        if state.startswith("mas"):
            _wait(page, "() => !document.getElementById('open-apps').hidden")
        else:
            _wait(page, "() => !document.getElementById('advanced').hidden")
        if state == "mas-apps":
            page.click("#open-apps")
            _wait(page, "() => document.querySelectorAll('#conn-services .conn-row').length === 3")
            _wait(page, "() => !document.getElementById('suite-env').hidden && !document.getElementById('suite-recheck').disabled")
        elif state in ("model", "mas-model"):
            page.click("#open-model")
            _wait(page, "() => document.querySelectorAll('#model-list .model-row').length === 1")
            page.fill("#model-url", "https://models.example.invalid")
            page.click("#model-list-names")
            _wait(page, "() => !document.getElementById('model-pick').hidden")
        elif state == "mas-folders":
            page.click("#open-folders")
            _wait(page, "() => document.querySelectorAll('#folders-list .folder-row').length === 5")
        elif state in ("main-armed", "main-armed-waiting"):
            page.click("#docker-purge")
            assert page.locator("#docker-purge").inner_text() == WAIT_LABEL
            if state == "main-armed":
                _purge_ready(page)
        elif state == "apps-env-armed":
            page.click("#open-apps")
            _wait(page, "() => !document.getElementById('suite-env').hidden")
            page.click("#suite-env-drop")
            _wait(page, "() => document.getElementById('suite-env-drop').textContent.startsWith('Press again')", timeout=3.0)
        elif state in ("apps", "apps-connect"):
            page.click("#open-apps")
            page.wait_for_selector("#apps-list .app-row")
            _wait(page, "() => document.querySelectorAll('#conn-services .conn-row').length === 3")
            if state == "apps-connect":
                page.click("button[aria-label='Connect Example CRM']")
        elif state in ("agents", "agents-connected"):
            page.click("#open-agents")
            page.wait_for_selector("#agents-list .note")
            if state == "agents-connected":
                page.fill("#agent-name", "Gemini CLI")
                page.click("#agent-connect")
                page.wait_for_selector("#agent-result:not([hidden])")
                page.wait_for_selector("#agents-list .agent-row")
        elif state not in ("main", "mas-main"):
            page.click("#open-about")
            page.wait_for_selector("#about-error:not([hidden])" if state == "about-error" else "#about-body h3")
        if state == "about-viewer":
            page.click("button[aria-label='View LICENSE']")
            page.wait_for_selector("#viewer:not([hidden])")
        page.evaluate(axe_src)
        res = page.evaluate("async (tags) => await axe.run(document, {runOnly: {type: 'tag', values: tags}})", AXE_TAGS)
        violations = [(v["id"], v["impact"], [n["target"] for n in v["nodes"]][:4]) for v in res["violations"]]
        assert violations == [], violations
        assert page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 0, "horizontal overflow"
        assert _viol(page) == [] and problems == []
        ctx.close()
    finally:
        a.close()


def test_the_agents_screen_connects_lists_and_disconnects_without_ever_showing_a_token(browser, served):
    ctx, page, problems, _ = _open(browser, served, _stub())
    page.evaluate("window.__calls.length = 0")
    page.click("#open-agents")
    _wait(page, "() => !document.getElementById('view-agents').hidden")
    _wait(page, "() => document.getElementById('agents-list').textContent.includes('No agent is connected.')")
    assert _calls(page) == ["agents_list"]

    page.click("#agent-connect")                       # no name: refused in the page, nothing is sent
    _wait(page, "() => !document.getElementById('agents-error').hidden")
    assert _calls(page) == ["agents_list"]

    page.fill("#agent-name", "Gemini CLI")
    page.select_option("#agent-client", "gemini-cli")
    page.click("#agent-connect")
    _wait(page, "() => !document.getElementById('agent-result').hidden")
    connect = [c for c in page.evaluate("window.__calls") if c["name"] == "agents_connect"]
    assert connect and connect[0]["args"] == {"name": "Gemini CLI", "client": "gemini-cli"}      # no grants, no expiry: the sidecar decides
    shown = page.inner_text("#view-agents")
    assert "projects.read, missions.read, sources.read" in shown and "30 days" in shown
    assert "RAILS_AGENT_TOKEN_FILE" in page.inner_text("#agent-result-config")
    assert "rla_" not in page.content()                # no credential is ever put in the page
    _wait(page, "() => document.querySelectorAll('#agents-list .agent-row').length === 1")

    page.click("#agents-list .agent-row button")
    _wait(page, "() => document.getElementById('agents-list').textContent.includes('No agent is connected.')")
    assert [c for c in page.evaluate("window.__calls") if c["name"] == "agents_disconnect"][0]["args"] == {"id": "agent_9"}

    page.click("#agents-back")
    _wait(page, "() => document.getElementById('view-agents').hidden")
    assert page.evaluate("document.activeElement.id") == "open-agents"
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_the_agents_view_says_what_the_app_found_about_each_agent_and_where_to_fix_it(browser, served):
    # release audit SNAP-M1: an agent whose settings no longer lead to the app was listed as if all were well
    ctx, page, problems, _ = _open(browser, served, _stub())
    base = {"client": "claude-desktop", "grants": ["projects.read"], "created_at": 1.8e9, "last_used_at": 1.8e9, "active": True}
    page.evaluate("(a) => window.__setAgents(a)", [
        {**base, "id": "agent_1", "name": "old settings", "health": {"state": "needs_settings", "detail": "x", "setup": []}},
        {**base, "id": "agent_2", "name": "lost token", "health": {"state": "needs_reconnect", "detail": "x"}},
        {**base, "id": "agent_3", "name": "quiet", "health": {"state": "not_seen", "detail": "The app is not running, so no agent can reach it now."}},
        {**base, "id": "agent_4", "name": "older sidecar"},
        {**base, "id": "agent_5", "name": "store", "health": {"state": "needs_settings", "action": "connect_again", "detail": "x"}},
        {**base, "id": "agent_6", "name": "unknown", "health": {"state": "not_seen", "action": "copy_settings", "setup": [],
                                                                "detail": "... copy the new settings below into the client ..."}}])
    page.click("#open-agents")
    _wait(page, "() => document.querySelectorAll('#agents-list .agent-row').length === 6")
    rows = page.eval_on_selector_all("#agents-list .agent-row", "rs => rs.map(r => r.textContent)")
    assert "no longer lead to this app" in rows[0] and "copy its new settings" in rows[0]
    assert "token file is missing" in rows[1] and "press Reconnect" in rows[1]
    assert "Not confirmed" in rows[2] and "app is not running" in rows[2] and "since the app started" not in rows[2]
    assert "revoke it and connect it again" in rows[4] and "copy" not in rows[4]
    assert "Not confirmed" in rows[5] and "Connections, Agents" in rows[5] and "below" not in rows[5]   # this view shows no settings
    assert page.eval_on_selector_all("#agents-list .agent-row:nth-child(4) .agent-health", "n => n.length") == 0
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_the_agents_note_says_what_an_agent_connected_here_may_do_and_where_to_give_more():
    # UIA-19: the launcher connects read-only agents; the browser's Agents page is where change permissions are given, one by one
    html = (ROOT / "deploy" / "launcher" / "ui" / "index.html").read_text(encoding="utf-8")
    note = re.search(r'<p class="note" id="agents-note">(.*?)</p>', html, re.S).group(1)
    assert "can only read projects, missions and sources" in note and "cannot approve anything" in note
    assert "Agents page in the browser" in note and "lists each permission" in note


def test_the_default_build_says_its_agent_settings_name_a_private_token_file_and_hold_no_credential(browser, served):
    # WX-2: settings that name the token file (RAILS_TOKEN_FILE) are not described as carrying the credential, shown only this once
    ctx, page, problems, _ = _open(browser, served, _stub(agent_file_setup=True))
    page.click("#open-agents")
    _wait(page, "() => document.getElementById('agents-list').textContent.includes('No agent is connected.')")
    page.fill("#agent-name", "Claude Desktop")
    page.select_option("#agent-client", "claude-desktop")
    page.click("#agent-connect")
    _wait(page, "() => document.querySelectorAll('#agent-result-setups pre').length === 2")
    note = page.inner_text("#agent-result-note")
    assert note == ("It may read: projects.read, missions.read, sources.read. It stops working in 30 days. Copy the settings for your client: "
                    "they hold no credential, only where the agent's private token file is on this device and the helper that reads it. "
                    "Anyone who can read that file can read what this agent may read, until you disconnect it."), note
    assert "shown only this once" not in note and "contain the agent's credential" not in note
    assert "RAILS_TOKEN_FILE" in page.inner_text("#agent-result-setups") and "RAILS_TOKEN=" not in page.inner_text("#agent-result-setups")
    assert page.is_hidden("#agent-result-config")
    assert _viol(page) == [] and problems == []
    ctx.close()


# ------------------------------------------------------------------------------- the Mac App Store flavour (cargo feature `mas`)
def test_the_mas_flavour_connects_an_agent_with_settings_shown_once_and_gone_when_the_view_is_left(browser, served):
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="mas"))
    page.click("#open-agents")
    _wait(page, "() => document.getElementById('agents-list').textContent.includes('No agent is connected.')")
    page.fill("#agent-name", "Claude Desktop")
    page.select_option("#agent-client", "claude-desktop")
    page.click("#agent-connect")
    _wait(page, "() => document.querySelectorAll('#agent-result-setups pre').length === 3")
    shown = page.inner_text("#agent-result")
    assert "Claude Desktop" in shown and "Claude Code" in shown and "rails-mcp" in shown and "node" not in shown
    assert "shown only this once" in shown and page.is_hidden("#agent-result-config")
    assert page.inner_text("#agent-result-note") == (           # the Store build's sentence, unchanged by WX-2
        "It may read: projects.read, missions.read, sources.read. It stops working in 30 days. Copy the settings for your client now: they "
        "contain the agent's credential and are shown only this once. Anyone who has them can read what this agent may read, until you "
        "disconnect it.")
    # review F1 of #1154: every client's settings start the helper; the bare web address is folded under Advanced, with its warning
    visible = [p.inner_text() for p in page.locator("#agent-result-setups pre").all() if p.is_visible()]
    assert len(visible) == 2 and not any("http://" in t or "Authorization" in t for t in visible)
    details = page.locator("#agent-result-setups details.agent-advanced")
    assert details.count() == 1 and details.evaluate("d => !d.open") and "Advanced" in details.locator("summary").inner_text()
    details.locator("summary").click()
    assert "takes the port first receives the token" in details.inner_text() and "http://127.0.0.1:47615" in details.inner_text()
    assert page.locator("#agent-result-setups button").count() == 3
    page.click("#agents-back")
    _wait(page, "() => document.getElementById('view-agents').hidden")
    assert "rla_" not in page.content()                # gone from the page once the view is left
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_the_mas_flavour_offers_no_web_address_when_the_app_holds_no_agent_port(browser, served):
    # review F2 of #1154: with no agent port held there is no web address at all, and the note says why
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="mas", agent_port_held=False))
    page.click("#open-agents")
    _wait(page, "() => document.getElementById('agents-list').textContent.includes('No agent is connected.')")
    page.fill("#agent-name", "Claude Code")
    page.select_option("#agent-client", "claude-code")
    page.click("#agent-connect")
    _wait(page, "() => document.querySelectorAll('#agent-result-setups pre').length === 2")
    shown = page.inner_text("#agent-result")
    assert "No web address is offered" in shown and "http://" not in shown and "Advanced" not in shown
    assert page.locator("#agent-result-setups details").count() == 0
    page.click("#agents-back")
    _wait(page, "() => document.getElementById('view-agents').hidden")
    assert "rla_" not in page.content()
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_the_mas_flavour_shows_no_docker_controls_and_never_calls_a_docker_command(browser, served):
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="mas"))
    _wait(page, "() => !document.getElementById('open-apps').hidden")
    page.wait_for_timeout(200)
    calls = _calls(page)
    assert "flavour" in calls
    assert not [c for c in calls if "docker" in c or c in ("list_installable_apps", "apps_status", "apply_selected_apps")], calls
    assert page.evaluate("document.getElementById('advanced').hidden") is True
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_the_mas_flavour_does_not_offer_the_agent_runtime_device_report_and_the_desktop_build_still_does(browser, served):
    # "Check this device" runs `redevops-sidecar bootstrap`: the agent runtime's readiness checks (the device is "not verified" on
    # macOS) and a model line read only from environment variables; no hardware or model discovery (that is the Model
    # view's "Look for a model server"). The Store build must not show it; the desktop builds keep it (launcher-window gates).
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="mas"))
    _wait(page, "() => document.title === 'rAIls Apps'")
    assert page.locator("#check").count() == 0
    assert page.locator("#out").inner_text() == "Click \u201cStart & open\u201d to begin."
    main = page.locator("#view-main").inner_text()
    assert "Check this device" not in main and "Start & open" in main
    assert "device_report" not in _calls(page)
    assert page.locator("#model-detect").count() == 1              # model-server discovery stays, in the Model view
    assert _viol(page) == [] and problems == []
    ctx.close()
    ctx, page, problems, _ = _open(browser, served, _stub())
    _wait(page, "() => !document.getElementById('open-apps').hidden")
    assert page.locator("#check").count() == 1 and page.locator("#check").is_visible()
    assert "Check this device" in page.locator("#out").inner_text()
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_the_mas_flavour_shows_the_store_name_and_no_candidate_or_docker_wording(browser, served):
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="mas"))
    _wait(page, "() => document.title === 'rAIls Apps'")
    assert page.locator("h1").inner_text() == "rAIls Apps"
    assert page.locator("#release-line").count() == 0
    main = page.locator("#view-main").inner_text()
    assert "Docker" not in main and "candidate" not in main.lower() and "r0-prime" not in main.lower(), main
    assert page.locator("#tagline").inner_text() == "Your apps as one governed system, on your Mac."
    assert not page.locator("#about-private-note").text_content().startswith("Private candidate")
    assert _viol(page) == [] and problems == []
    ctx.close()


# Words App Review reads as a beta, demo or candidate (Guidelines 2.1, 2.2), and the default build's names: none may appear in what
# the Store build's launcher shows of its identity.
STORE_ABSENT = ("candidate", "r0-prime", "r0prime", "preview", "beta", "private", "test build", "release line", "agentic apps")


def _facts(page) -> dict:
    """The About view's facts as {term: value}."""
    return page.evaluate("""() => { const o = {}; const dl = document.querySelector('#about-body dl.facts');
      for (const dt of dl.querySelectorAll('dt')) o[dt.textContent] = dt.nextElementSibling.textContent; return o; }""")


def test_the_mas_about_view_shows_the_store_identity_and_no_default_build_or_candidate_wording(browser, served):
    """The Store build ships the default build's About record (product "Agentic Apps R0-prime" 0.1.1, release line r0-prime, build mode
    private-candidate, bundle identifier ...r0prime, launcher version 0.1.1, source not published): About / Legal shows the Store name and
    the bundle's own version, build number and identifier, and no release line, build mode, launcher version or candidate wording."""
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="mas"))
    _wait(page, "() => document.title === 'rAIls Apps'")
    page.click("#open-about")
    page.wait_for_selector("#about-body dl.facts")
    facts = _facts(page)
    assert facts["Product"] == "rAIls Apps" and facts["Version"] == "1.0" and facts["Build"] == "3", facts
    assert facts["Bundle identifier"] == "io.redevops.agentic-apps.r0prime.mas", facts
    assert "Release line" not in facts and "Launcher version" not in facts, facts
    shown = "\n".join(k + " " + v for k, v in facts.items() if k != "Bundle identifier").lower()
    assert "0.1.1" not in shown and not [w for w in STORE_ABSENT if w in shown], facts
    # the record says the source is not published: the sentence has no candidate wording here
    source = page.locator("#about-body section[aria-labelledby='h-source'] > div > p").first.inner_text()
    assert source == "Source access for this build is not published yet.", source
    note = page.locator("#about-private-note").inner_text().lower()
    assert not [w for w in STORE_ABSENT if w in note], note
    assert _calls(page).count("store_identity") == 1
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_the_mas_about_view_shows_an_approved_text_under_a_plain_heading_and_keeps_the_tag_of_one_not_approved(browser, served):
    """Store build 4 UI audit B4-02: the Store window's About showed LEGAL.* slot ids and "Approved text, signature verified" badges, and a
    note about "the state of each legal slot ... clearance". As on the web About page, an approved text is plain legal text under its
    heading; a text that is not approved keeps its tag, so a missing approval stays visible."""
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="mas", record_override=_all_states))
    _wait(page, "() => document.title === 'rAIls Apps'")
    page.click("#open-about")
    page.wait_for_selector("#about-body .legal-text")
    ok = page.locator(".legal-text[data-slot='LEGAL.COPYRIGHT_LINE']")
    assert ok.locator("h3").inner_text() == "Copyright" and ok.locator(".slot-text").inner_text() == "Approved fixture text."
    body = page.locator("#about-body").inner_text()
    assert "LEGAL.COPYRIGHT_LINE" not in body and "signature verified" not in body.lower()
    assert page.locator(".slot.unverified-draft .slot-tag").inner_text() == "Unverified draft, not an approved text"
    assert page.locator("#about-private-note").inner_text() == "Licence, warranty and source-code information for this version."
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_the_mas_about_view_leaves_out_what_the_bundle_does_not_state(browser, served):
    """A Store identity that is missing (the command failed or gave empty values): no version, build or identifier row, and still
    none of the default build's values."""
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="mas", store_identity={"bundle_identifier": "", "version": "", "build": ""}))
    _wait(page, "() => document.title === 'rAIls Apps'")
    page.click("#open-about")
    page.wait_for_selector("#about-body dl.facts")
    facts = _facts(page)
    assert facts["Product"] == "rAIls Apps" and not {"Version", "Build", "Bundle identifier", "Release line", "Launcher version"} & set(facts), facts
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_the_default_about_view_keeps_the_records_name_release_line_and_build_mode(browser, served):
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="default"))
    _wait(page, "() => window.__calls.some((c) => c.name === 'flavour')")
    page.click("#open-about")
    page.wait_for_selector("#about-body dl.facts")
    facts = page.locator("#about-body dl.facts").inner_text()
    assert "Agentic Apps R0-prime" in facts and "Release line" in facts and "r0-prime" in facts and "Private candidate" in facts, facts
    assert "rAIls Apps" not in facts
    d = _facts(page)
    assert d["Version"] == "0.1.1" and d["Build"] == "Private candidate" and d["Launcher version"] == "0.1.1", d
    assert d["Bundle identifier"] == "io.redevops.agentic-apps.r0prime", d
    source = page.locator("#about-body section[aria-labelledby='h-source'] > div > p").first.inner_text()
    assert source == "Source access for this build is not published yet (private candidate).", source
    assert "store_identity" not in _calls(page)
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_the_default_flavour_still_shows_the_docker_controls_and_not_the_connected_view(browser, served):
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="default"))
    _wait(page, "() => !document.getElementById('advanced').hidden")
    page.click("#open-apps")
    _wait(page, "() => !document.getElementById('view-apps').hidden")
    assert page.evaluate("document.getElementById('open-folders').hidden") is True, "no Folders view outside the Mac App Store build"
    assert page.evaluate("document.getElementById('apps-docker').hidden") is False
    page.wait_for_selector("#apps-list .app-row")
    _wait(page, "() => document.querySelectorAll('#conn-services .conn-row').length === 3")
    assert page.evaluate("document.getElementById('view-apps').contains(document.getElementById('conn'))")
    # the default build has no Folders view
    assert not [c for c in _calls(page) if c.startswith("folders_")]
    assert _viol(page) == [] and problems == []
    ctx.close()


@pytest.mark.parametrize("flavour", ["default", "mas"])
def test_the_apps_screen_is_the_same_in_both_builds_the_suite_from_its_manifest_its_status_and_its_command(browser, served, flavour):
    """B-M4: the rows are the configuration's (the imported manifest's console, suites and cores, then what the person linked), in that
    order; each is probed at the health path its manifest names; the status is text; Open sends the address to the launcher. The page
    shows the command that starts the suite in the folder the manifest names, and never runs it. Only the words about where the suite
    runs differ between the builds."""
    ctx, page, problems, requested = _open(browser, served, _stub(flavour=flavour))
    a, other = served
    _wait(page, "() => !document.getElementById('open-apps').hidden")
    if flavour == "default":
        _wait(page, "() => !document.getElementById('advanced').hidden")
    page.evaluate("window.__calls.length = 0")
    page.click("#open-apps")
    _wait(page, "() => !document.getElementById('view-apps').hidden")
    _wait(page, "() => document.querySelectorAll('#conn-services .conn-row').length === 3")
    _wait(page, "() => !document.getElementById('suite-recheck').disabled")
    assert page.evaluate("document.getElementById('view-apps').contains(document.getElementById('conn'))")
    assert page.evaluate("document.getElementById('view-linked')") is None, "one Apps view in every build"
    names = page.evaluate("Array.from(document.querySelectorAll('#conn-services .conn-name')).map((e) => e.textContent)")
    assert names == ["Projects", "Revenue suite", "Suite CRM"], "console, suites, then the person's links"
    probe = [c["args"] for c in page.evaluate("window.__calls") if c["name"] == "linked_urls_status"]
    assert probe == [{"urls": ["http://192.0.2.10:8090", "http://192.0.2.10:8301", "https://crm.example.invalid"], "health": ["/healthz", "/health", ""]}]
    states = page.evaluate("Array.from(document.querySelectorAll('#conn-services .linked-state')).map((e) => [e.textContent, e.className])")
    assert states[0] == ["Running.", "linked-state state-up"]
    assert states[1] == ["Not reachable: <b>nothing</b> is listening there.", "linked-state state-down"], "the status is text, never markup"
    assert page.locator("#conn-services b").count() == 0 and page.locator("#view-apps a").count() == 0
    # how the suite is started: the folder from the manifest, the command, never run here
    how = page.inner_text("#suite-how")
    assert "/Users/example/agentic-os/deploy/apps" in how and "./suite.sh up" in how and "./suite.sh status" in how and "rails-suite" in how
    if flavour == "mas":
        assert how.startswith("The suite runs outside this app") and "Docker" not in how and "Apply" not in how
    else:
        # the default build's Apply (Docker profiles) is on the same screen: the words do not contradict it (review of #1200, F-5)
        assert how.startswith("This app does not run ./suite.sh") and "does not start or stop" not in how
        assert "Apply, above, only starts or stops the checked domain suites' containers" in how
    # the commands are folded under "Show the commands" (Store build 4 UI audit B4-04): there, and shown when opened
    assert page.text_content("#suite-cmd") == "cd '/Users/example/agentic-os/deploy/apps'\n./suite.sh up\n./suite.sh status"
    page.click("#suite-cmd-box summary")
    assert page.inner_text("#suite-cmd") == "cd '/Users/example/agentic-os/deploy/apps'\n./suite.sh up\n./suite.sh status"
    assert not [c for c in _calls(page) if c.startswith("linked_apps") or c in ("linked_app_open", "apply_selected_apps")]
    # check again: the same probe
    page.evaluate("window.__calls.length = 0")
    page.click("#suite-recheck")
    _wait(page, "() => !document.getElementById('suite-recheck').disabled && document.querySelectorAll('.linked-state.state-up').length === 2")
    assert _calls(page) == ["linked_urls_status"]
    page.evaluate("window.__calls.length = 0")
    page.click("button[aria-label='Open Projects in the browser']")
    _wait(page, "() => document.getElementById('conn-status').textContent.startsWith('Opened')")
    assert page.evaluate("window.__calls") == [{"name": "linked_url_open", "args": {"url": "http://192.0.2.10:8090"}}]
    page.keyboard.press("Escape")
    _wait(page, "() => document.getElementById('view-apps').hidden")
    assert page.evaluate("document.activeElement.id") == "open-apps"
    assert all(u.startswith(a.base) or u.startswith("data:") for u in requested), "the page contacts no app itself"
    assert other.hits == []
    assert _viol(page) == [] and problems == []
    ctx.close()


@pytest.mark.parametrize("flavour", ["default", "mas"])
def test_without_an_imported_suite_the_apps_screen_says_how_to_start_one(browser, served, flavour):
    ctx, page, problems, _ = _open(browser, served, _stub(flavour=flavour, suite={}))
    _wait(page, "() => !document.getElementById('open-apps').hidden")
    page.click("#open-apps")
    _wait(page, "() => document.getElementById('suite-how').textContent.length > 0")
    how = page.inner_text("#suite-how")
    # said in words (Store build 4 UI audit B4-04): what the suite is, that it runs with Docker, where its guide is; the commands are folded
    assert "No suite is imported yet" in how and "Docker" in how and "deploy/apps" in how and "github.com/redevops-io/agentic-os" in how
    assert page.text_content("#suite-cmd") == "cd deploy/apps\n./suite.sh up\n./suite.sh status"
    assert page.evaluate("document.getElementById('suite-env').hidden") is True, "no model.env copy: no Forget control"
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_forget_needs_two_presses_and_stopping_the_tracking_of_copies_not_removed_explains_first_and_needs_its_own_two(browser, served):
    """The "forget it here" advice has a control: Forget (two deliberate presses, like Remove container data) sends suite_env_forget
    without drop_paths; while copies could not be removed, a separate control first says that a copy holding a key may remain at the
    named paths, and sends those paths (drop_paths) only on its own confirmed second press. The answer's words are shown as they are, as text."""
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="default", suite_env=json.loads(json.dumps(SUITE_ENV))), viewport=(640, 1100))
    _wait(page, "() => !document.getElementById('advanced').hidden")
    page.click("#open-apps")
    _wait(page, "() => !document.getElementById('suite-env').hidden")
    assert "keeps the suite's model.env up to date at: /Users/example/agentic-os/deploy/apps/.suite/rails-suite/model.env" in page.inner_text("#suite-env-text")
    items = page.evaluate("Array.from(document.querySelectorAll('#suite-env-list li')).map((e) => e.textContent)")
    assert items == ["/Volumes/Gone/suite/model.env: The suite folder at /Volumes/Gone/suite is gone. If you reset the suite, nothing is left to remove: "
                     "forget it here <b>(forget)</b>."]
    assert page.locator("#suite-env b").count() == 0
    # while a copy is kept up to date, only Forget is offered: stopping the tracking comes after it (review of #1200, F-1)
    assert page.is_visible("#suite-env-forget") and not page.is_visible("#suite-env-drop")
    forgets = lambda: [c["args"]["args"] for c in page.evaluate("window.__calls") if c["name"] == "config_action" and c["args"]["op"] == "suite_env_forget"]

    # one press arms; a quick second press inside the delay does nothing
    page.evaluate("document.getElementById('suite-env-forget').click(); document.getElementById('suite-env-forget').click();")
    page.wait_for_timeout(100)
    assert forgets() == [] and page.inner_text("#suite-env-forget") == "Armed: confirm available in a moment"
    assert "Not done yet." in page.inner_text("#suite-env-msg")
    _wait(page, "() => document.getElementById('suite-env-forget').textContent.startsWith('Press again')", timeout=3.0)
    page.click("#suite-env-forget")
    _wait(page, "() => document.getElementById('suite-env-msg').textContent.startsWith('Forgotten')")
    assert forgets() == [{}], "the plain forget never drops the copies that could not be removed"
    assert page.inner_text("#suite-env-msg") == "Forgotten: model.env was deleted. 1 copy could not be reached to be removed."
    assert not page.is_visible("#suite-env-forget") and page.is_visible("#suite-env-drop")

    # stop tracking: the first press explains where a key may remain; Escape cancels and nothing is sent
    page.click("#suite-env-drop")
    msg = page.inner_text("#suite-env-msg")
    assert "A copy of model.env holding a key may remain at: /Volumes/Gone/suite/model.env. If you stop" in msg and "delete them yourself" in msg
    page.keyboard.press("Escape")
    _wait(page, "() => document.getElementById('suite-env-msg').textContent.startsWith('Cancelled')")
    assert forgets() == [{}] and page.inner_text("#suite-env-drop") == "Stop tracking the copies not removed"
    assert page.evaluate("document.getElementById('view-apps').hidden") is False, "Escape disarms first; the view stays"
    # armed, then another click elsewhere disarms
    page.click("#suite-env-drop")
    page.click("#suite-env-text")
    _wait(page, "() => document.getElementById('suite-env-msg').textContent.startsWith('Cancelled')")
    assert forgets() == [{}]
    # armed, ready, confirmed: the paths shown are sent, and the answer's words are shown verbatim, as text
    page.click("#suite-env-drop")
    _wait(page, "() => document.getElementById('suite-env-drop').textContent.startsWith('Press again')", timeout=3.0)
    page.click("#suite-env-drop")
    _wait(page, "() => document.getElementById('suite-env').hidden")
    assert forgets() == [{}, {"drop_paths": ["/Volumes/Gone/suite/model.env"]}]
    assert page.inner_text("#suite-env-msg") == ("The app no longer tracks these copies, and a copy of model.env holding a key may remain at: "
                                                 "<b>/Volumes/Gone/suite/model.env</b>.")
    assert page.locator("#suite-env-msg b").count() == 0
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_stop_tracking_sends_the_paths_shown_on_the_first_press_and_never_a_copy_another_client_added_meanwhile(browser, served):
    """Review of #1200, D-1: the second press of "Stop tracking" sends the paths the first press showed (drop_paths), not "every copy
    pending now". A copy another client adds inside the armed window is not sent; it stays tracked and the answer names it."""
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="default", suite_env=json.loads(json.dumps(SUITE_ENV_WAITING))), viewport=(640, 1100))
    _wait(page, "() => !document.getElementById('advanced').hidden")
    page.click("#open-apps")
    _wait(page, "() => !document.getElementById('suite-env').hidden && !document.getElementById('suite-env-drop').hidden")
    forgets = lambda: [c["args"]["args"] for c in page.evaluate("window.__calls") if c["name"] == "config_action" and c["args"]["op"] == "suite_env_forget"]
    page.click("#suite-env-drop")
    assert "may remain at: /Volumes/Gone/suite/model.env. If you stop" in page.inner_text("#suite-env-msg")
    page.evaluate("window.__otherClientAddsPending({path: '/Volumes/Other/suite/model.env', since: 1.8e9, why: 'Added by another client.'})")
    _wait(page, "() => document.getElementById('suite-env-drop').textContent.startsWith('Press again')", timeout=3.0)
    page.click("#suite-env-drop")
    _wait(page, "() => document.getElementById('suite-env-msg').textContent.startsWith('The app no longer tracks')")
    assert forgets() == [{"drop_paths": ["/Volumes/Gone/suite/model.env"]}], "only the path shown on the first press is sent"
    assert page.inner_text("#suite-env-msg").endswith("Still tracked, because they were not in the list you confirmed: /Volumes/Other/suite/model.env.")
    items = page.evaluate("Array.from(document.querySelectorAll('#suite-env-list li')).map((e) => e.textContent)")
    assert items == ["/Volumes/Other/suite/model.env: Added by another client."]
    assert page.is_visible("#suite-env-drop"), "the copy the other client added can be stopped on its own, after its own first press"
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_a_check_started_before_a_re_render_stops_and_writes_nothing_onto_the_new_rows(browser, served):
    """Review of #1200, D-3: each status check has a generation. When the rows are rendered again, an older check stops between
    batches, writes no status onto the new rows and does not re-enable "Check again" while the newer check runs."""
    many = json.loads(json.dumps(LINKED_SERVICES)) + [{"id": f"own-{i:02d}", "label": f"Own {i:02d}", "url": f"https://own{i:02d}.example.invalid",
                                                        "source": "person"} for i in range(30)]
    stub = _stub(flavour="default").replace(json.dumps(LINKED_SERVICES), json.dumps(many))
    ctx, page, problems, _ = _open(browser, served, stub, viewport=(640, 1100))
    _wait(page, "() => !document.getElementById('advanced').hidden")
    page.click("#open-apps")
    _wait(page, "() => document.querySelectorAll('#conn-services .conn-row').length === 33 && !document.getElementById('suite-recheck').disabled")
    page.evaluate("window.__calls.length = 0; window.__holdProbe = true; window.__held = []")
    page.click("#suite-recheck")
    _wait(page, "() => window.__held.length === 1")
    # the rows are rendered again (a link removed) while the first batch of the older check is still out: a newer check starts
    page.click("button[aria-label='Remove the link to Own 29']")
    _wait(page, "() => window.__held.length === 2 && document.querySelectorAll('#conn-services .conn-row').length === 32")
    page.evaluate("const h = window.__held[0]; h.resolve(JSON.stringify(h.urls.map((u) => ({url: u, state: 'down', text: 'Stale answer.'}))))")
    page.wait_for_timeout(300)
    states = lambda: page.evaluate("Array.from(document.querySelectorAll('#conn-services .linked-state')).map((e) => e.textContent)")
    assert "Stale answer." not in states(), "the older check wrote nothing onto the new rows"
    assert page.evaluate("window.__held.length") == 2, "the older check stopped before its second batch"
    assert page.evaluate("document.getElementById('suite-recheck').disabled") is True, "the older check did not re-enable Check again"
    page.evaluate("window.__holdProbe = false; const h = window.__held[1]; h.resolve(JSON.stringify(h.urls.map((u) => ({url: u, state: 'up', text: 'Running.'}))))")
    _wait(page, "() => !document.getElementById('suite-recheck').disabled")
    assert set(states()) == {"Running."}
    probes = [len(c["args"]["urls"]) for c in page.evaluate("window.__calls") if c["name"] == "linked_urls_status"]
    assert probes == [24, 24, 8], "older check: one batch; newer check: every row, in two batches"
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_every_row_the_configuration_keeps_is_shown_with_open_and_remove_and_checked_in_batches(browser, served):
    """Review of #1200, F-4: with more rows than one probe takes (24), every row is still shown with Open and Remove (the configuration
    keeps at most 64), the person's links included, and every row is checked, in batches."""
    many = json.loads(json.dumps(LINKED_SERVICES)) + [{"id": f"own-{i:02d}", "label": f"Own {i:02d}", "url": f"https://own{i:02d}.example.invalid",
                                                        "source": "person"} for i in range(30)]
    stub = _stub(flavour="default").replace(json.dumps(LINKED_SERVICES), json.dumps(many))
    assert json.dumps(many) in stub
    ctx, page, problems, _ = _open(browser, served, stub, viewport=(640, 1100))
    _wait(page, "() => !document.getElementById('advanced').hidden")
    page.evaluate("window.__calls.length = 0")
    page.click("#open-apps")
    _wait(page, "() => document.querySelectorAll('#conn-services .conn-row').length === 33")
    _wait(page, "() => !document.getElementById('suite-recheck').disabled && !Array.from(document.querySelectorAll('#conn-services .linked-state'))"
                ".some((e) => e.textContent === 'Checking…' || e.textContent === 'Not checked yet.')")
    probes = [c["args"]["urls"] for c in page.evaluate("window.__calls") if c["name"] == "linked_urls_status"]
    assert [len(p) for p in probes] == [24, 9] and sum(probes, []) == [r["url"] for r in many[1:3]] + [many[0]["url"]] + [r["url"] for r in many[3:]]
    page.evaluate("window.__calls.length = 0")
    page.click("button[aria-label='Open Own 29 in the browser']")
    _wait(page, "() => document.getElementById('conn-status').textContent.startsWith('Opened')")
    assert page.evaluate("window.__calls") == [{"name": "linked_url_open", "args": {"url": "https://own29.example.invalid"}}]
    page.click("button[aria-label='Remove the link to Own 29']")
    _wait(page, "() => document.querySelectorAll('#conn-services .conn-row').length === 32")
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_the_mas_folders_view_lists_paths_as_text_adds_through_the_panel_and_removes_by_id(browser, served):
    ctx, page, problems, requested = _open(browser, served, _stub(flavour="mas"))
    a, other = served
    _wait(page, "() => !document.getElementById('open-folders').hidden")
    page.evaluate("window.__calls.length = 0")
    page.click("#open-folders")
    _wait(page, "() => document.querySelectorAll('#folders-list .folder-row').length === 5")
    assert _calls(page) == ["folders_list"]
    assert page.evaluate("document.activeElement.id") == "folders-title"
    assert page.input_value("#folder-path-0123456789ab") == "/Users/example/Documents/Policies"
    assert page.get_attribute("#folder-path-0123456789ab", "readonly") is not None
    rows = page.locator("#folders-list .folder-row")
    assert rows.nth(0).locator(".folder-state").inner_text() == "Readable."
    assert rows.nth(1).locator(".folder-state").inner_text().startswith("Not available")
    # OS-store check 11.1 (chmod000): a held folder that cannot be read is never said to be readable
    locked = rows.nth(3).locator(".folder-state")
    assert locked.inner_text() == ("Not readable: this app is not allowed to read this folder now (for example, its permissions were changed). "
                                   "Change them back, or remove it and choose another folder.")
    assert "state-unreadable" in locked.get_attribute("class")
    # a state word the page does not know is shown as not available, never as readable
    assert rows.nth(4).locator(".folder-state").inner_text().startswith("Not available")
    assert [rows.nth(i).locator(".folder-state").inner_text() for i in range(5)].count("Readable.") == 2
    # a path is a value, never markup, and never a link
    assert page.input_value("#folder-path-fedcba987654") == "/Users/example/<img src=x onerror=window.__pwn=1>"
    assert page.locator("#view-folders img").count() == 0 and page.locator("#view-folders a").count() == 0
    assert page.evaluate("window.__pwn") is None

    page.evaluate("window.__calls.length = 0")
    page.click("#folders-choose")
    _wait(page, "() => document.getElementById('folders-status').textContent === 'Added 1 folder.'")
    assert _calls(page) == ["folders_choose", "folders_list"]
    assert page.input_value("#folder-path-00000000c0de") == "/Users/example/Downloads/contracts"
    assert page.evaluate("document.activeElement.id") == "folders-choose"

    page.evaluate("window.__calls.length = 0")
    page.click("button[aria-label='Remove access to /Volumes/Archive/2025']")
    _wait(page, "() => document.getElementById('folders-status').textContent.startsWith('Removed access')")
    calls = page.evaluate("window.__calls")
    assert calls[0] == {"name": "folders_remove", "args": {"id": "abcdef012345"}}, "only the id is sent"
    assert page.locator("#folder-path-abcdef012345").count() == 0

    page.keyboard.press("Escape")
    _wait(page, "() => document.getElementById('view-folders').hidden")
    assert page.evaluate("document.activeElement.id") == "open-folders"
    assert all(u.startswith(a.base) or u.startswith("data:") for u in requested)
    assert other.hits == []
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_a_refused_folder_is_said_in_an_alert_and_the_list_stays(browser, served):
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="mas", choose_fails=True))
    _wait(page, "() => !document.getElementById('open-folders').hidden")
    page.click("#open-folders")
    _wait(page, "() => document.querySelectorAll('#folders-list .folder-row').length === 5")
    page.click("#folders-choose")
    _wait(page, "() => !document.getElementById('folders-error').hidden")
    assert "did not give access" in page.inner_text("#folders-error")
    assert page.locator("#folders-list .folder-row").count() == 5
    assert page.evaluate("document.getElementById('folders-choose').disabled") is False
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_the_mas_model_view_picks_a_local_model_saves_a_remote_one_and_never_shows_a_key(browser, served):
    """UIA-05: the Store build's Model view. Rows are text; Test shows the sidecar's words; a local model is picked from what was found; a
    remote address needs the outside-network confirmation; the typed key is sent once, cleared, and never appears in the page."""
    key = "sk-test-ZQ9-launcher-key"
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="mas"), viewport=(640, 1100))
    _wait(page, "() => !document.getElementById('open-model').hidden")
    page.click("#open-model")
    _wait(page, "() => document.querySelectorAll('#model-list .model-row').length === 1")
    assert page.evaluate("document.activeElement.id") == "model-title"
    row = page.locator("#model-list .model-row").first.inner_text()
    # B8-01: the selected row says "Selected" (an older sidecar without the status fields: from `serving`), never "Answers your questions."
    assert "<img src=x" in row and "Selected." in row and "Answers your questions" not in row and "No key." in row
    assert page.evaluate("window.__pwn") is None
    page.click("#model-list .model-row button:has-text('Test')")
    _wait(page, "() => /The model answered/.test(document.querySelector('#model-list .model-result').textContent)")
    page.click("#model-detect")
    _wait(page, "() => document.querySelectorAll('#model-local .model-row').length === 2")
    page.click("#model-local button[aria-label='Use llama3.2:latest from Ollama']")
    _wait(page, "() => document.querySelectorAll('#model-list .model-row').length === 2")
    use = [c for c in page.evaluate("window.__calls") if c["name"] == "model_use_local"][0]["args"]
    assert use == {"url": "http://127.0.0.1:11434", "model": "llama3.2:latest", "categories": ["question", "knowledge"]}
    page.fill("#model-url", "https://models.example.invalid")
    page.fill("#model-name", "gpt-x")
    page.fill("#model-key", key)
    page.click("#model-save")
    _wait(page, "() => !document.getElementById('model-outside-row').hidden")
    assert "outside your trust boundary" in page.locator("#model-error").inner_text()
    page.check("#model-outside")
    page.click("#model-save")
    _wait(page, "() => document.querySelectorAll('#model-list .model-row').length === 3")
    assert page.input_value("#model-key") == "" and page.evaluate("window.__keysSent") == 1
    assert "Key: saved." in page.locator("#model-list").inner_text()
    assert key not in page.content() and key not in page.locator("body").inner_text()
    if os.environ.get("RDO_LAUNCHER_SHOTS"):
        page.screenshot(path=os.path.join(os.environ["RDO_LAUNCHER_SHOTS"], "launcher-model-view.png"), full_page=True)
    page.click("#model-list .model-row:nth-child(3) button:has-text('Test')")
    _wait(page, "() => /refused the key/.test(document.querySelectorAll('#model-list .model-result')[2].textContent)")
    page.click("#model-list .model-row:nth-child(3) button:has-text('Remove')")
    _wait(page, "() => document.querySelectorAll('#model-list .model-row').length === 2")
    page.keyboard.press("Escape")
    _wait(page, "() => !document.getElementById('view-main').hidden")
    assert page.evaluate("document.activeElement.id") == "open-model"
    assert _viol(page) == [] and problems == []
    ctx.close()


# B8-01: a keyed endpoint selected while the credential store is closed (the sidecar's status as ModelEgress.model_status says it)
_CLOSED_ID = "me_00b8010001"
_CLOSED_WORDS = ("https://models.example.invalid (m2) is selected, but it cannot answer now: its key cannot be read (the app's credential "
                 "store is not open). To read the saved key: press Start & open in the app's window again.")
_CLOSED_ENDPOINTS = [{"id": _CLOSED_ID, "url": "https://models.example.invalid", "model": "m2", "boundary": "outside", "categories": ["question"],
                      "key_env": "", "key_stored": True, "selected": True, "key": "inaccessible", "usable": False, "problem": "key_inaccessible",
                      "problem_words": "Its key is saved, but it cannot be read now (the app's credential store is not open). It is kept: nothing "
                                       "needs to be entered again.", "serves_questions": False, "in_use": False},
                     {"id": "me_00b8010002", "url": "http://127.0.0.1:11434", "model": "llama3.2:latest", "boundary": "inside",
                      "categories": ["question"], "key_env": "", "key_stored": False, "selected": False, "key": "none_needed", "usable": True,
                      "problem": None, "problem_words": "", "serves_questions": False, "in_use": False}]


@pytest.mark.parametrize("problem,key,pill,key_line,closed", [
    ("key_inaccessible", "inaccessible", "Selected · cannot answer now.", "Key: saved, but it cannot be read now. It is not removed: once the app's credential store opens again, it is used without being entered again.", True),
    ("key_missing", "missing", "Selected · key missing.", "Key: missing. Type it again under API key below, then Save this address again.", False),
    # B8-01 N-FD1: its key file is gone while the store is closed: missing, and typed again only once the store opens
    ("key_missing", "missing", "Selected · key missing.", "Key: missing. It can be typed again under API key below once the app's credential store is open, then Save this address again.", True),
    (None, "readable", "Selected.", "Key: saved.", False),
])
def test_the_model_view_says_selected_and_whether_it_can_answer_now(browser, served, problem, key, pill, key_line, closed):
    """The launcher's Model view shows the sidecar's one status: "Selected" is the person's choice, and a selected endpoint whose key cannot be
    read (or is missing) says so; its key line says the key is kept. Never "Answers your questions."."""
    eps = json.loads(json.dumps(_CLOSED_ENDPOINTS))
    usable = problem is None
    eps[0].update(key=key, usable=usable, problem=problem, serves_questions=usable, in_use=usable)
    words = {"key_inaccessible": _CLOSED_WORDS,
             "key_missing": "https://models.example.invalid (m2) is selected, but its key is missing. Enter the key again in Settings › Models.",
             None: "Your questions go to https://models.example.invalid (m2)."}[problem]
    view = {"credentials": {"available": not closed}, "serving": _CLOSED_ID, "selected": _CLOSED_ID,
            "answering": _CLOSED_ID if usable else None, "selected_problem": problem, "selected_words": words, "selected_remedy": None}
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="mas", model_endpoints=eps, model_view=view), viewport=(640, 1100))
    _wait(page, "() => !document.getElementById('open-model').hidden")
    page.click("#open-model")
    _wait(page, "() => document.querySelectorAll('#model-list .model-row').length === 2")
    first, second = (page.locator("#model-list .model-row").nth(i).inner_text() for i in (0, 1))
    assert (pill + " " + words) in first and key_line in first
    assert "cannot be read now" not in first or problem == "key_inaccessible"
    assert "Answers your questions" not in first + second and "In use" not in first + second
    assert "Allowed, not selected." in second and "No key." in second
    assert _viol(page) == [] and problems == []
    ctx.close()


#: The key line of a row whose saved key cannot be read now and that cannot answer for another reason too (it needs confirming again, or its
#: key may not travel to it): nothing is promised of the store opening, only that the key is not removed (B8-01 N-R2; the words of
#: redevops-projects ContextPlaces.tsx keyWords).
_NOT_REMOVED_ONLY = "Key: saved, but it cannot be read now. It is not removed."


@pytest.mark.parametrize("key,key_line", [("readable", "Key: saved."), ("inaccessible", _NOT_REMOVED_ONLY)])
def test_the_model_view_says_an_address_that_needs_confirming_again(browser, served, key, key_line):
    """B8-01 N1: an endpoint saved as inside whose address no longer counts as inside (TF-11) is used for nothing until it is confirmed again.
    Its row says that in the sidecar's words (problem_words) and gives the boundary it has now (outside), never "Allowed, not selected. On this
    computer or its network." as for an endpoint that could be used."""
    from agentic_os.model_egress import NEEDS_CONSENT
    eps = [{"id": _CLOSED_ID, "url": "http://0.0.0.0:8000", "model": "m2", "boundary": "inside", "categories": ["question"], "key_env": "",
            "key_stored": True, "needs_consent": True, "selected": False, "key": key, "usable": False, "problem": "needs_consent",
            "problem_words": NEEDS_CONSENT, "serves_questions": False, "in_use": False}]
    words = ("The model you chose for Sidekick needs your confirmation again: its address no longer counts as inside your network. Nothing is "
             "sent to it, or to any other model, until you confirm it in Settings › Models.")
    view = {"credentials": {"available": key != "inaccessible"}, "serving": None, "selected": None, "answering": None,
            "selected_problem": "needs_consent", "selected_words": words, "selected_remedy": "Confirm it again in Settings › Models."}
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="mas", model_endpoints=eps, model_view=view), viewport=(640, 1100))
    _wait(page, "() => !document.getElementById('open-model').hidden")
    page.click("#open-model")
    _wait(page, "() => document.querySelectorAll('#model-list .model-row').length === 1")
    row = page.locator("#model-list .model-row").first.inner_text()
    assert ("Not selected: it needs your confirmation again. " + NEEDS_CONSENT) in row and "Outside this computer's network." in row, row
    assert "Allowed, not selected" not in row and "On this computer or its network" not in row and key_line in row
    assert "used without being entered again" not in row and "opens again" not in row, row
    assert _viol(page) == [] and problems == []
    ctx.close()


@pytest.mark.parametrize("key,key_line", [("readable", "Key: saved."), ("inaccessible", _NOT_REMOVED_ONLY)])
def test_the_model_view_says_a_selected_address_a_key_may_not_travel_to_cannot_answer(browser, served, key, key_line):
    """B8-01 N-A1: a selected endpoint with a kept key at a plain-http address outside this computer's network (saved before F5) is sent
    nothing. The sidecar's status says so (problem "https_required", usable false) and the Model view shows it as it shows any problem that
    keeps a selected model from answering: "Selected · cannot answer now." with the sidecar's words, never "Selected. Your questions go to"."""
    remedy = ("Use the server's https:// address in Settings › Models or, if the server needs no key, remove its saved key: tick “Remove the "
              "key saved for this address and model” in Settings › Models, then Authorize this address again.")
    words = ("http://0.0.0.0:8000 (m2) is selected, but it cannot answer now: a key is sent only over https:// to an address outside this "
             f"computer and its private network. {remedy}")
    eps = [{"id": _CLOSED_ID, "url": "http://0.0.0.0:8000", "model": "m2", "boundary": "outside", "categories": ["question"], "key_env": "",
            "key_stored": True, "selected": True, "key": key, "usable": False, "problem": "https_required",
            "problem_words": "Nothing is sent to it: a key is sent only over https:// to an address outside this computer and its private "
                             f"network. {remedy}", "serves_questions": False, "in_use": False}]
    view = {"credentials": {"available": key != "inaccessible"}, "serving": _CLOSED_ID, "selected": _CLOSED_ID, "answering": None,
            "selected_problem": "https_required", "selected_words": words, "selected_remedy": remedy}
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="mas", model_endpoints=eps, model_view=view), viewport=(640, 1100))
    _wait(page, "() => !document.getElementById('open-model').hidden")
    page.click("#open-model")
    _wait(page, "() => document.querySelectorAll('#model-list .model-row').length === 1")
    row = page.locator("#model-list .model-row").first.inner_text()
    assert ("Selected · cannot answer now. " + words) in row and "Outside this computer's network." in row and key_line in row, row
    assert "Your questions go to" not in row and "Selected. " not in row and "Start & open" not in row, row
    assert "used without being entered again" not in row and "opens again" not in row, row
    assert _viol(page) == [] and problems == []
    ctx.close()


@pytest.mark.parametrize("store", ["the computer's keychain", "your desktop's keyring", "Windows Credential Manager", None])
@pytest.mark.parametrize("problem", ["The credential key could not be read (the Keychain prompt was cancelled or denied).", ""])
def test_the_home_says_when_the_saved_keys_could_not_be_read_at_start(browser, served, problem, store):
    """B8-01 N-L5: after a cancelled, denied or timed-out prompt the service runs without its saved keys; the home says so with the launcher's
    reason (open_ui's key_problem) and what to do, not only the Model view. With the keys read, it says nothing about them. N-C2: the store is
    named as the launcher names this platform's (open_ui's key_store, credentials_key.rs STORE_NAME), never "the keyring" on a Mac; Windows
    Credential Manager is not unlocked and asks nothing, so nothing is said of unlocking there. An older launcher (no key_store) names none."""
    answer = {"opened": "confirmed", "detail": "", "link": "", "key_problem": problem, **({"key_store": store} if store else {})}
    ctx, page, problems, _ = _open(browser, served, _stub(open_ui=answer))
    page.click("#start")
    _wait(page, "() => document.getElementById('out').textContent.includes('opened in your browser')")
    out = page.locator("#out").inner_text()
    if problem:
        lead = "Saved keys cannot be read now: " + problem + " Press “Start & open” again to read them once more"
        hint = {"Windows Credential Manager": ""}.get(store, " (unlock " + (store or "the computer's secret store") + " or answer the prompt if one asks)")
        assert (lead + hint + "; the running app then gets them, with no restart.") in out, out
        if store == "the computer's keychain":
            assert "keyring" not in out, out
    else:
        assert "Saved keys cannot be read" not in out
    assert _viol(page) == [] and problems == []
    ctx.close()


@pytest.mark.parametrize("saved", [True, False])
def test_the_home_says_a_key_that_does_not_open_the_saved_keys_without_offering_start_and_open(browser, served, saved):
    """B8-01 W-N2: when the key the launcher handed over does not open the saved keys (the store's item was replaced), the running app keeps
    its store closed. The home said nothing; it now gives the sidecar's own words (open_ui's key_mismatch: desktop_credentials
    key_mismatch_words / KEY_LOST_NOTHING_SAVED), and never "Press Start & open again", which does not change it. With no saved keys in the
    folder (key_saved false, W-C7), it does not say that saved keys cannot be read."""
    words = ("The keys saved in this app were locked with a different key than the one Windows Credential Manager gave the app now, so they "
             "cannot be opened. Nothing was changed. If the app's entry in Windows Credential Manager was replaced or removed, restore it and "
             "start the app again.")
    answer = {"opened": "confirmed", "detail": "", "link": "", "key_problem": "", "key_mismatch": words, "key_saved": saved,
              "key_store": "Windows Credential Manager"}
    ctx, page, problems, _ = _open(browser, served, _stub(open_ui=answer))
    page.click("#start")
    _wait(page, "() => document.getElementById('out').textContent.includes('opened in your browser')")
    out = page.locator("#out").inner_text()
    lead = "Saved keys cannot be read now: " if saved else "The app's credential store is not open: "
    assert (lead + words) in out, out
    assert "read them once more" not in out and "no restart" not in out and ("Saved keys cannot be read" in out) is saved, out
    assert _viol(page) == [] and problems == []
    ctx.close()


@pytest.mark.parametrize("store", ["Windows Credential Manager", "your desktop's keyring"])
def test_the_home_offers_to_read_saved_keys_again_only_when_there_are_some(browser, served, store):
    """B8-01 W-C7: the launcher's words for an item missing from the store with only a key check value in the folder say "That folder holds
    no saved keys"; the home then said "Saved keys cannot be read now: … Press Start & open again to read them once more". With no saved
    keys (open_ui's key_saved false) it names the closed store and adds no such step."""
    problem = ("The app's credentials folder C:\\x was set up with a key that is missing from Windows Credential Manager, so no new key was "
               "made. Nothing was changed. That folder holds no saved keys, so nothing is lost by starting it again: quit the app, move the "
               "folder C:\\x away (or delete the file key-check in it), then start the app again. A new key and a new credentials folder are "
               "then set up.")
    answer = {"opened": "confirmed", "detail": "", "link": "", "key_problem": problem, "key_mismatch": "", "key_saved": False, "key_store": store}
    ctx, page, problems, _ = _open(browser, served, _stub(open_ui=answer))
    page.click("#start")
    _wait(page, "() => document.getElementById('out').textContent.includes('opened in your browser')")
    out = page.locator("#out").inner_text()
    assert ("The app's credential store is not open: " + problem) in out, out
    assert "Saved keys cannot be read" not in out and "read them once more" not in out and "no restart" not in out, out
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_the_home_adds_no_unlock_step_after_a_missing_item(browser, served):
    """B8-01 N-D4: with the store's item missing (keys saved), the launcher's cause already says to restore it and press Start & open (or to
    start again without the keys). The home appended "Press Start & open again to read them once more (unlock … or answer the prompt …)",
    which cannot help. With open_ui's key_unlock false, the cause is said alone."""
    problem = ("Saved keys exist in /x/credentials, but the key that opens them is missing from the computer's keychain, so no new key was made "
               "(it could not open them). Nothing was changed. If the keychain item can be restored (from a backup, or the computer and user "
               "they were saved on), restore it, then press Start & open in the app's window again.")
    answer = {"opened": "confirmed", "detail": "", "link": "", "key_problem": problem, "key_mismatch": "", "key_saved": True,
              "key_unlock": False, "key_store": "the computer's keychain"}
    ctx, page, problems, _ = _open(browser, served, _stub(open_ui=answer))
    page.click("#start")
    _wait(page, "() => document.getElementById('out').textContent.includes('opened in your browser')")
    out = page.locator("#out").inner_text()
    assert ("Saved keys cannot be read now: " + problem) in out, out
    assert "read them once more" not in out and "unlock" not in out and "answer the prompt" not in out, out
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_the_model_view_gives_the_mismatch_words_not_start_the_app_once(browser, served):
    """B8-01 W-N2: with a key that does not open the saved keys (the sidecar's credentials problem "key_mismatch") the Model view added "Start
    the app once (Start & open) to open its credential store", which does not help while the app runs. The store note gives the sidecar's
    words, which say what does; the "Start the app once" line is not shown. A store that is closed for another reason keeps it."""
    words = ("The keys saved in this app were locked with a different key than the one Windows Credential Manager gave the app now, so they "
             "cannot be opened. Nothing was changed. If the app's entry in Windows Credential Manager was replaced or removed, restore it and "
             "start the app again.")
    for creds, start_once in (({"available": False, "store": "", "words": words, "problem": "key_mismatch"}, False),
                              ({"available": False, "store": "", "words": "This app's credential store is not open."}, True)):
        ctx, page, problems, _ = _open(browser, served, _stub(flavour="default", model_view={"credentials": creds}), viewport=(640, 1100))
        _wait(page, "() => window.__calls.some((c) => c.name === 'flavour')")
        page.click("#open-model")
        _wait(page, "() => document.querySelectorAll('#model-list .model-row').length >= 1")
        text = page.locator("#model-store").inner_text() + "\n" + page.locator("#model-list").inner_text()
        assert creds["words"] in text, text
        assert ("Start the app once (Start & open)" in text) is start_once, text
        assert _viol(page) == [] and problems == []
        ctx.close()


def test_a_save_while_the_store_is_closed_says_the_saved_key_is_kept_without_contradiction(browser, served):
    """B8-01 W-C4 / N-L3: with the store closed only NEW keys wait; the key saved earlier stays. The two lines no longer contradict."""
    problem = "The credential key could not be read (the Keychain prompt was cancelled or denied)."
    view = {"credentials": {"available": False}, "keychain_problem": problem}
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="default", model_view=view, model_kept_key=True), viewport=(640, 1100))
    _wait(page, "() => window.__calls.some((c) => c.name === 'flavour')")
    page.click("#open-model")
    _wait(page, "() => document.querySelectorAll('#model-list .model-row').length === 1")
    page.fill("#model-url", "http://127.0.0.1:18443")
    page.fill("#model-name", "broken-model")
    page.click("#model-save")
    _wait(page, "() => !document.getElementById('model-save-anyway').hidden")
    page.click("#model-save-anyway")
    _wait(page, "() => /Saved http/.test(document.getElementById('model-status').textContent)")
    err, status = page.locator("#model-error").inner_text(), page.locator("#model-status").inner_text()
    assert (problem + " A new key cannot be saved until this is solved; a key saved earlier is kept.") in err, err
    assert "A key cannot be saved until this is solved" not in err
    assert "Saved http://127.0.0.1:18443, with the key saved earlier kept." in status, status
    assert "The address was kept although its test did not pass" in status and "with its key." not in status, status
    assert _viol(page) == [] and problems == []
    ctx.close()


#: What the launcher's keychain read says after a keyless start, per platform (credentials_key.rs): the Model view's note must not depend on it.
_KEYLESS_PROBLEMS = {"darwin": "The credential key could not be read (the Keychain prompt was cancelled or denied).",
                     "win32": "The credential key could not be read (Credential Manager error 1312).",
                     "linux": "The credential key could not be unlocked in your keyring (org.freedesktop.Secret.Error.IsLocked)."}


@pytest.mark.parametrize("platform", sorted(_KEYLESS_PROBLEMS))
@pytest.mark.parametrize("key_saved", [False, True, None])
def test_the_model_view_claims_a_saved_key_only_when_the_folder_holds_one(browser, served, platform, key_saved):
    """B8-01 N-R3 (the W-C7 rule, launcher side): after a keyless start with no saved key in the app's folder (`key_saved` false, main.rs
    keys_saved beside the keychain problem), the Model view's note said "a key saved earlier is kept". It now says nothing of a saved key
    then; with saved keys (or an older launcher that does not say) the words are as before."""
    problem = _KEYLESS_PROBLEMS[platform]
    view = {"credentials": {"available": False}, "keychain_problem": problem, **({} if key_saved is None else {"key_saved": key_saved})}
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="default", model_view=view), viewport=(640, 1100))
    _wait(page, "() => window.__calls.some((c) => c.name === 'flavour')")
    page.click("#open-model")
    _wait(page, "() => !document.getElementById('model-error').hidden")
    err = page.locator("#model-error").inner_text()
    if key_saved is False:
        assert err.strip() == problem + " A new key cannot be saved until this is solved.", err
        assert "saved earlier" not in err and "is kept" not in err, err
    else:
        assert err.strip() == problem + " A new key cannot be saved until this is solved; a key saved earlier is kept.", err
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_save_tests_first_and_keeps_a_failing_endpoint_only_after_save_anyway(browser, served):
    """Release gate: Save runs the test, shows its result, and refuses a failing endpoint unless the person chooses "Save anyway". Listing an
    outside address asks it only after the outside-network confirmation (review C-6)."""
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="default"), viewport=(640, 1100))
    _wait(page, "() => window.__calls.some((c) => c.name === 'flavour')")
    page.click("#open-model")
    _wait(page, "() => document.querySelectorAll('#model-list .model-row').length === 1")
    page.fill("#model-url", "https://outside-list.example.invalid")
    page.click("#model-list-names")
    _wait(page, "() => !document.getElementById('model-outside-row').hidden")
    assert "outside your trust boundary" in page.locator("#model-error").inner_text()
    page.check("#model-outside")
    page.click("#model-list-names")
    _wait(page, "() => !document.getElementById('model-pick').hidden")
    lists = [c["args"] for c in page.evaluate("window.__calls") if c["name"] == "model_list"]
    assert "allowExternal" not in lists[0] and lists[1]["allowExternal"] is True
    page.fill("#model-name", "broken-model")
    page.click("#model-save")
    _wait(page, "() => !document.getElementById('model-save-anyway').hidden")
    err = page.locator("#model-error").inner_text()
    assert "the test failed" in err and "<b>HTTP 404</b>" in err and page.locator("#view-model b").count() == 0
    assert page.locator("#model-list .model-row").count() == 1, "nothing was kept"
    page.click("#model-save-anyway")
    _wait(page, "() => document.querySelectorAll('#model-list .model-row').length === 2")
    saves = [c["args"] for c in page.evaluate("window.__calls") if c["name"] == "model_set_remote"]
    assert "saveAnyway" not in saves[0] and saves[1]["saveAnyway"] is True and saves[1]["model"] == "broken-model"
    assert "kept although its test did not pass" in page.locator("#model-status").inner_text()
    assert page.evaluate("document.getElementById('model-save-anyway').hidden") is True
    page.fill("#model-name", "gpt-x")
    page.click("#model-save")
    _wait(page, "() => !document.getElementById('model-outside-row').hidden")     # each save confirms the outside address again
    page.check("#model-outside")
    page.click("#model-save")
    _wait(page, "() => /Test: The model answered/.test(document.getElementById('model-status').textContent)")
    assert "saveAnyway" not in [c["args"] for c in page.evaluate("window.__calls") if c["name"] == "model_set_remote"][-1]
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_the_default_flavour_has_the_model_view_lists_models_and_sends_roles_only_when_ticked(browser, served):
    key = "sk-test-LM4-list-key"
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="default"), viewport=(640, 1100))
    _wait(page, "() => window.__calls.some((c) => c.name === 'flavour')")
    assert page.evaluate("document.getElementById('open-model').hidden") is False
    assert not [c for c in _calls(page) if c.startswith("model_")], "nothing is asked before the view opens"
    page.click("#open-model")
    _wait(page, "() => document.querySelectorAll('#model-list .model-row').length === 1")
    page.fill("#model-url", "https://models.example.invalid")
    page.fill("#model-key", key)
    page.click("#model-list-names")
    _wait(page, "() => !document.getElementById('model-pick').hidden")
    call = [c for c in page.evaluate("window.__calls") if c["name"] == "model_list"][0]["args"]
    assert call == {"url": "https://models.example.invalid", "key": key, "id": ""}
    opts = page.eval_on_selector_all("#model-pick option", "os => os.map((o) => o.value)")
    assert opts == ["", "gpt-x", "gpt-y", "<b>z</b>"] and page.locator("#view-model b").count() == 0
    page.select_option("#model-pick", "gpt-y")
    assert page.input_value("#model-name") == "gpt-y"
    assert page.input_value("#model-key") == key, "listing does not keep the key; it stays in its field for Save"
    page.check("#model-role-apps")
    page.click("#model-detect")
    _wait(page, "() => document.querySelectorAll('#model-local .model-row').length === 2")
    page.click("#model-local button[aria-label='Use qwen3:8b from Ollama']")
    _wait(page, "() => document.querySelectorAll('#model-list .model-row').length === 2")
    use = [c for c in page.evaluate("window.__calls") if c["name"] == "model_use_local"][0]["args"]
    assert use == {"url": "http://127.0.0.1:11434", "model": "qwen3:8b", "categories": ["question", "knowledge"], "roles": ["apps"]}
    page.keyboard.press("Escape")
    _wait(page, "() => !document.getElementById('view-main').hidden")
    assert page.input_value("#model-key") == "" and key not in page.content()
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_the_connections_send_secret_fields_once_as_password_inputs_and_empty_them(browser, served):
    key = "good-key-QX7"
    ctx, page, problems, requested = _open(browser, served, _stub(flavour="default"), viewport=(640, 1100))
    a, other = served
    _wait(page, "() => !document.getElementById('advanced').hidden")
    page.click("#open-apps")
    _wait(page, "() => document.querySelectorAll('#conn-list .conn-row').length === 1")
    assert "anyone who can read your files" in page.inner_text("#conn-store")
    page.click("button[aria-label='Connect Example CRM']")
    assert page.get_attribute("#conn-f-example_crm-api_key", "type") == "password"
    assert page.get_attribute("#conn-f-example_crm-base_url", "type") == "text"
    page.fill("#conn-f-example_crm-base_url", "https://crm.example.invalid")
    page.fill("#conn-f-example_crm-api_key", "wrong-key")
    page.click("button[aria-label='Connect and check Example CRM']")
    _wait(page, "() => /refused the key/.test(document.getElementById('conn-status').textContent)")
    assert page.input_value("#conn-f-example_crm-api_key") == "" and page.input_value("#conn-f-example_crm-base_url") == ""
    page.fill("#conn-f-example_crm-base_url", "https://crm.example.invalid")
    page.fill("#conn-f-example_crm-api_key", key)
    page.click("button[aria-label='Connect and check Example CRM']")
    _wait(page, "() => /accepted it/.test(document.getElementById('conn-status').textContent)")
    sent = [c for c in page.evaluate("window.__calls") if c["name"] == "config_action" and c["args"]["op"] == "connect"]
    assert sent[-1]["args"] == {"op": "connect", "args": {"provider": "example_crm", "fields": {"base_url": "https://crm.example.invalid", "api_key": key}}}
    assert key not in page.content() and page.locator("#conn b").count() == 0
    assert "Checked with Example CRM <b>now</b>" in page.inner_text("#conn-list")
    page.click("button[aria-label='Check Example CRM']")
    _wait(page, "() => /connection works/.test(document.getElementById('conn-status').textContent)")
    page.click("button[aria-label='Disconnect Example CRM']")
    _wait(page, "() => /^Disconnected/.test(document.getElementById('conn-status').textContent)")
    # linked services: link one, open one through the launcher, remove one
    page.fill("#conn-link-id", "ledger")
    page.fill("#conn-link-url", "http://192.0.2.30")
    page.click("#conn-link")
    _wait(page, "() => !document.getElementById('conn-error').hidden")
    assert "https://" in page.inner_text("#conn-error")
    page.fill("#conn-link-url", "https://ledger.example.invalid")
    page.click("#conn-link")
    _wait(page, "() => document.querySelectorAll('#conn-services .conn-row').length === 4")
    page.evaluate("window.__calls.length = 0")
    page.click("button[aria-label='Open Suite CRM in the browser']")
    _wait(page, "() => document.getElementById('conn-status').textContent.startsWith('Opened')")
    assert page.evaluate("window.__calls") == [{"name": "linked_url_open", "args": {"url": "https://crm.example.invalid"}}]
    page.click("button[aria-label='Remove the link to ledger']")
    _wait(page, "() => document.querySelectorAll('#conn-services .conn-row').length === 3")
    # Import suite connections: the system's file chooser; the page sends the chosen files' texts, never a path (integrator
    # decision on #1187), and shows what was imported without any key
    assert "deploy/apps/.suite/" in page.inner_text("#conn-manifest-note"), "the full desktop names the suite's default folder"
    manifest = '{"schema": "aos.suite-manifest/v1", "secrets": {"store": "file", "path": "/abs/keys.env", "format": "dotenv"}, "services": []}'
    keys_text = "LAGO_API_KEY=lago-key-DO-NOT-STORE\nPOSTIZ_API_KEY=\n"
    def choose(files):
        page.evaluate("window.__calls.length = 0")
        with page.expect_file_chooser() as fc:
            page.click("#conn-import")
        assert fc.value.is_multiple()
        fc.value.set_files([{"name": n, "mimeType": "text/plain", "buffer": t.encode()} for n, t in files])
    choose([("keys.env", keys_text)])
    _wait(page, "() => /choose connection-manifest.json/.test(document.getElementById('conn-error').textContent)")
    assert [c for c in page.evaluate("window.__calls") if c["name"] == "config_action"] == [], "nothing is sent without the manifest"
    choose([("connection-manifest.json", "{}")])
    _wait(page, "() => /not a suite manifest/.test(document.getElementById('conn-error').textContent)")
    assert [c["args"] for c in page.evaluate("window.__calls") if c["name"] == "config_action"] == [{"op": "import_manifest", "args": {"manifest": "{}"}}]
    choose([("connection-manifest.json", manifest), ("keys.env", keys_text)])
    _wait(page, "() => /^Imported: 2 linked, 1 of 1 apps connected/.test(document.getElementById('conn-status').textContent)")
    assert "POSTIZ_API_KEY is empty" in page.inner_text("#conn-status") and page.evaluate("document.getElementById('conn-error').hidden")
    # the Store build's answer: the lines for the suite's model.env, shown as text, the key's place named, never a key
    assert "cannot write outside its own folder" in page.inner_text("#conn-status")
    assert page.evaluate("document.getElementById('conn-suite-env').hidden") is False
    assert page.inner_text("#conn-suite-env").splitlines()[0] == "REDEVOPS_LLM_BASE_URL=http://127.0.0.1:8000/v1"
    assert page.locator("#conn-suite-env *").count() == 0
    sent = [c["args"] for c in page.evaluate("window.__calls") if c["name"] == "config_action"]
    assert sent[0] == {"op": "import_manifest", "args": {"manifest": manifest, "keys": keys_text}} and "path" not in sent[0]["args"]
    assert "lago-key-DO-NOT-STORE" not in page.content()
    assert all(u.startswith(a.base) or u.startswith("data:") for u in requested), "the page contacts no app itself"
    assert other.hits == []
    assert _viol(page) == [] and problems == []
    ctx.close()


def test_without_the_config_command_the_connections_become_a_plain_note(browser, served):
    ctx, page, problems, _ = _open(browser, served, _stub(flavour="mas", config_mode="unsupported"))
    _wait(page, "() => !document.getElementById('open-apps').hidden")
    page.click("#open-apps")
    _wait(page, "() => !document.getElementById('conn-unsupported').hidden")
    assert page.evaluate("document.getElementById('conn-body').hidden") is True
    assert page.evaluate("document.getElementById('conn-manifest-default').hidden") is True, "no default suite folder in the Store build"
    assert page.evaluate("document.getElementById('conn-error').hidden") is True
    assert "Use Apps in the browser" in page.inner_text("#conn-unsupported")
    assert _viol(page) == [] and problems == []
    ctx.close()
