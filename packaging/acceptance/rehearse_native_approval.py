"""Rehearsal of the native approval test on a sidecar, with the SESSION API standing in for the person's click.
It proves the agent side and the expected outcomes on the exact signed binary before the person does the real run in the app window.
  python3 -I rehearse_native_approval.py SIDECAR_BINARY EVIDENCE_DIR
The real run (NATIVE_APPROVAL_CHECKLIST.md) replaces the two session-API decisions by the person's clicks in the window."""
import hashlib, json, os, re, subprocess, sys, tempfile, threading, time, urllib.error, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import native_approval_agent as NA

side, evdir = sys.argv[1], sys.argv[2]
os.makedirs(evdir, exist_ok=True)
LOGF = os.path.join(evdir, "rehearsal-agent-log.jsonl")
home = tempfile.mkdtemp(prefix="aos-rehearsal-")
env = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "HOME": home, "TMPDIR": home}
proc = subprocess.Popen([side, "serve", "--exit-on-stdin-eof"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
LOG = []
threading.Thread(target=lambda: [LOG.append(l.decode("utf-8", "replace")) for l in iter(proc.stdout.readline, b"")], daemon=True).start()
BASE, SESSION, RESULTS = "http://127.0.0.1:8787", {}, []
HERE = os.path.dirname(os.path.abspath(__file__))


def http(method, path, body=None, anonymous=False):
    h = {"content-type": "application/json"}
    if SESSION and not anonymous:
        h["X-Agentic-Session"] = SESSION["token"]
        if method not in ("GET", "HEAD"):
            h["X-Agentic-CSRF"] = SESSION["csrf"]
    req = urllib.request.Request(BASE + path, method=method, data=json.dumps(body).encode() if body is not None else None, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try: return e.code, json.loads(raw)
        except ValueError: return e.code, raw.decode("utf-8", "replace")


def http_bearer(method, path, token):
    req = urllib.request.Request(BASE + path, method=method, headers={"Authorization": "Bearer " + token})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), str(detail)[:200]))
    print(("PASS " if ok else "FAIL ") + name + ("  " + str(detail)[:160] if detail else ""), flush=True)


def agent(*cmd):
    p = subprocess.run([sys.executable, "-I", os.path.join(HERE, "native_approval_agent.py"), "--server", SERVER, "--log", LOGF, *cmd],
                       capture_output=True, text=True, timeout=120, env={"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "HOME": home})
    last = [json.loads(l) for l in open(LOGF) if l.strip()][-1]
    return last


try:
    for _ in range(60):
        try:
            if http("GET", "/", anonymous=True)[0] == 200: break
        except Exception: pass
        time.sleep(1)
    code = None
    for _ in range(30):
        m = re.search(r"#lc=([A-Za-z0-9_-]+)", "".join(LOG))
        if m: code = m.group(1); break
        time.sleep(1)
    s, d = http("POST", "/api/local/session", {"code": code}, anonymous=True)
    SESSION.update(token=d.get("session_token") or d.get("session") or d.get("token"), csrf=d.get("csrf_token") or d.get("csrf"))
    check("1 the app opens a session with its one-time code", s == 200)
    s, d = http("GET", "/api/approvals"); check("2 a fresh install has nothing waiting", s == 200 and d["waiting"] == [] and d["recent"] == [])
    s, d = http("POST", "/api/local-agents", {"name": "Native approval test", "grants": ["projects.read", "apps.use", "apps.install"], "days": 1, "client": "generic"})
    check("3 the person connects an agent that may PROPOSE applications", s == 200, s)
    # the agent is started exactly as the app's connect answer says (since 0.8.6: the bundled rails-mcp helper, the token in its env);
    # the answer holds the token, so it is kept in the rehearsal's private home (mkdtemp, 0700), never in the evidence
    SERVER = os.path.join(home, "agent-server.json")
    with open(os.open(SERVER, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(d["mcp_server"], f)
    t = agent("tools")["tools"]
    check("4 the agent is offered request/status tools and NO install/approve/decide tool", "apps_request_install" in t and "apps_request_status" in t and not any(("approve" in x or "decide" in x or x in ("apps_install",)) for x in t), t)
    ra = agent("propose", "A")["result"]; rb = agent("propose", "B")["result"]
    ida = (ra.get("output") or {}).get("request_id"); idb = (rb.get("output") or {}).get("request_id")
    check("5 the agent's two proposals are accepted as PENDING requests", bool(ida and idb) and ra["output"].get("state") == "pending" and rb["output"].get("state") == "pending" and not ra["output"].get("executed"), f"{ida} {idb} state={ra.get('output',{}).get('state')}")
    s, d = http("GET", "/api/approvals"); w = d["waiting"]
    check("6 both proposals are waiting in the Approvals screen", len(w) == 2, [ (c.get("origin"), c.get("title") or c.get("summary")) for c in w ])
    check("7 nothing is installed before a decision", http("GET", "/api/applications")[1] in ([], {"applications": []}) or not json.dumps(http("GET", "/api/applications")[1]).count("native-test"))
    cards = {c["ref"].split("/")[-1] if "/" in str(c.get("ref")) else c.get("record_id"): c for c in w}
    ca, cb = None, None
    for c in w:
        text = json.dumps(c)
        if "native-test-approved" in text: ca = c
        if "native-test-rejected" in text: cb = c
    check("8 each card names the application and carries a digest of what was shown", bool(ca and cb and ca.get("digest") and cb.get("digest")), [sorted(ca)[:8] if ca else None])
    st = agent("self-approve", ida, (ca or {}).get("digest", "x"))["http_status"]
    check("9 the AGENT's own credential cannot decide an approval (refused)", st in (401, 403), st)
    check("10 the proposal is still waiting after that attempt", len(http("GET", "/api/approvals")[1]["waiting"]) == 2)
    sa = agent("status", ida)["result"]
    check("11 the agent sees its request as still pending and not executed", (sa.get("output") or {}).get("state") == "pending" and (sa.get("output") or {}).get("executed") is False, json.dumps(sa)[:140])
    # the person's decisions (the window's clicks, here through the session API)
    oa = "writes"; ra_id = ida
    s, d = http("POST", f"/api/approvals/{oa}/{ra_id}/decision", {"decision": "approve", "digest": ca["digest"], "attested": True})
    check("12 the person APPROVES A", s == 200, (s, str(d)[:140]))
    s, d = http("POST", f"/api/approvals/writes/{idb}/decision", {"decision": "reject", "digest": cb["digest"], "attested": True})
    check("13 the person REJECTS B", s == 200, (s, str(d)[:140]))
    apps = json.dumps(http("GET", "/api/applications")[1])
    check("14 A is installed and B is not", "native-test-approved" in apps and "native-test-rejected" not in apps, apps[:160])
    ra_status, rb_status = agent("status", ida)["result"], agent("status", idb)["result"]
    problems = NA.decision_outcomes(ra_status, rb_status)
    check("15 the agent sees A as executed and verified and B as rejected and not executed (read from the state fields)", not problems, "; ".join(problems) or json.dumps([ra_status.get("output", {}).get("state"), rb_status.get("output", {}).get("state")]))
    s, d = http("GET", "/api/approvals"); check("16 nothing is waiting any more; both decisions are in the record", s == 200 and d["waiting"] == [] and len(d["recent"]) >= 2, len(d.get("recent", [])))
    s, d = http("GET", "/api/local-agents"); aid = d["agents"][0]["id"]
    agent_token = NA.server_token(json.load(open(SERVER)))
    s, d = http("POST", f"/api/local-agents/{aid}/revoke", {}); check("17 the person revokes the agent", s == 200, s)
    t2 = agent("tools")
    # An empty tool list is what a crashed bridge gives too, so the refusal itself is read: the revoked credential, sent to the gateway, is answered 401 or 403.
    refused = http_bearer("GET", "/api/agent-gateway/capabilities", agent_token) if agent_token else None
    check("18 the revoked agent's credential no longer works (the gateway refuses it, and the bridge offers no tools)", not t2.get("tools") and refused in (401, 403), (t2.get("tools"), refused))
finally:
    try: proc.stdin.close()
    except Exception: pass
    try: proc.wait(timeout=15)
    except Exception: proc.terminate()
    ok = sum(1 for _, o, _ in RESULTS if o)
    print(f"\nREHEARSAL {ok}/{len(RESULTS)} passed; sidecar stopped by pid {proc.pid}")
    json.dump([{"check": n, "ok": o, "detail": dt} for n, o, dt in RESULTS], open(os.path.join(evdir, "rehearsal-results.json"), "w"), indent=1)
    with open(side, "rb") as f:                      # the binary this ran on, named beside the result (the retention check requires it)
        digest = hashlib.sha256(f.read()).hexdigest()
    json.dump({"artifact": os.path.basename(side), "sha256": digest, "sidecar_sha256": digest}, open(os.path.join(evdir, "tested.json"), "w"), indent=1)
    EXIT = 0 if RESULTS and all(o for _, o, _ in RESULTS) and len(RESULTS) >= 18 else 1
sys.exit(EXIT)
