# Local API security: the sidecar's loopback capability

Purpose: the desktop sidecar (`redevops-sidecar serve`, `agentic-os-projects`) serves the Projects UI
and its API on `127.0.0.1`. Loopback is not an access control. Any process on the machine, and any web
page open in the user's browser, can send requests to it. This document describes how the API is made
deny-by-default, what that protects, what it does not, and the exact contract a launcher implements.

Implementation: `agentic_os/local_capability.py` (the gate), `agentic_os/local_serve.py` (`serve`),
`agentic_os/local_capability_ui.py` + `agentic_os/local_capability_shim.js` (UI side),
`agentic_os/projects_api.py` (hook: `create_app(capability=...)`, `mounted_app`, `main`).
Tests: `tests/test_local_capability.py`, `tests/test_local_api_attack_regression.py`.

## 1. The defect this fixes

In the frozen v0.3.2 sidecar the app was built with `CORSMiddleware(allow_origins=["*"])` and no
authentication. A web page the user visited could run

```
fetch("http://127.0.0.1:8787/api/sources/confirm", {method: "POST", headers: {"Content-Type": "application/json"},
       body: JSON.stringify({sources: [{kind: "files", location: "/Users/<name>/Documents"}]})})
```

and read the answer: the sidecar walked the folder and returned file counts and names. Evidence level
OBSERVED twice: against the copied unsigned sidecar (audit), and again for this work in a headless
Chromium against the feeca065 tree (status 200 with the folder listing; the same page against the fixed
tree gets a 403 on the preflight and a 403 on the simple POST, and nothing is read).

## 2. Threat model

| Actor | Capability | Protected? |
|---|---|---|
| Malicious web page in the user's browser (cross-origin `fetch`, forms, `<img>`, navigations) | Send requests to `127.0.0.1:<port>` with the browser's ambient state | Yes |
| DNS rebinding page (attacker hostname re-pointed to 127.0.0.1) | Same-origin from the browser's view; sends `Host: attacker` | Yes (Host allowlist) |
| Other local web app or server on another port of 127.0.0.1/localhost (same-site) | The browser sends cookies for the host to it, whatever the port; it can make requests to us | Yes: the session is not a cookie (it is a header token kept in the UI origin's `sessionStorage`, which is port-scoped), and requests are also checked by Origin, `Sec-Fetch-Site` and the CSRF header |
| Another OS user on the same machine (shared host) | Connect to the loopback port; read other users' process arguments; read system logs (members of `adm` / `systemd-journal`); list or read files in world-readable places | Yes. The secret is in memory only, never in argv or on disk. The URL the launcher opens carries only a sign-in transaction id, which is not a credential (section 4.3): it may be in an opener's argv, a system log or history, and another account that uses it only reaches the person, who sees a code their own page does not show. A sign-in is approved without asking only when the browser's connection belongs to the app's own OS account (or by the person in the launcher window). |
| A stale or foreign process holding the sidecar's port | Be mistaken for the sidecar by the launcher | Yes (HMAC handshake, section 5) |
| Malware running as the same OS user | Read launcher memory, the browser's storage, the process list, attach a debugger | NO. Out of scope. |
| A compromised user session or browser (extension, XSS in the UI) | Act with the session | NO (an XSS inside the UI origin acts as the user; the CSP reduces this surface) |
| Network attacker | Reach the port | Not applicable while bound to loopback; with `PROJECTS_HOST` non-loopback the traffic is plain HTTP (section 7) |

The controls are layered so that no single browser mechanism (CORS, `Origin`) is relied on:

1. Capability required for every request (secret-derived session). This is the control.
2. Host allowlist, `Origin` same-origin, `Sec-Fetch-Site`, custom CSRF header, refusal of preflights:
   defence in depth for the browser case.
3. Loopback bind, memory-only secret, headers (CSP, `nosniff`, `no-referrer`, frame denial, `no-store`).

## 3. Behaviour

Deny by default. Every request needs a session, except:

* `GET`/`HEAD` of the static UI files (the exact set of files in the UI directory, plus `/` and
  `/index.html`, plus `/local-capability-shim.js`; dot-files, `/api/...` and `/docs`, `/redoc`,
  `/openapi.json` are never public);
* `GET`/`HEAD` of the exact About paths registered by `agentic_os/about_ui.py`: `/about/`, `/about/app.js`,
  `/about/app.css`, `/about/about.json` and one `/about/files/<slug>` per shipped licence file named in the
  verified build record (`docs/ABOUT_LEGAL_UI.md`). No directory mount and no path parameter: any other
  `/about/...` path, and any other method, is gated like everything else (401);
* `POST /api/local/session` (exchange a launch code), `POST /api/local/claim` and `POST /api/local/claim/redeem` (a page's
  sign-in request and its collection, 4.3), `POST /api/local/handshake`, `POST /api/local/launch-code` and the launcher's
  sign-in operations `POST /api/local/signin`, `/signin/revoke`, `/signin/requests`, `/signin/decide` (authenticated by HMAC
  proof), which are answered by the gate itself and never reach the app.

All 21 API routes, `/docs`, `/redoc`, `/openapi.json`, unknown paths (they answer 401, not 404, so the
route table is not an oracle), and the agent-gateway routes when `AGENT_GATEWAY_TOKEN` enables them,
require the session. The gate is an ASGI middleware wrapped around the outermost app, so it also covers
`PROJECTS_BASE_PATH` mounts. WebSocket connections are refused.

Order of checks for a gated request: Host, preflight refusal, Origin, `Sec-Fetch-Site`, then the route
class (session endpoints, or the `X-Agentic-Session` header and, for non-`GET`/`HEAD` methods, the CSRF header).

No CORS: no `Access-Control-*` header is ever emitted (any the app produced is stripped); `OPTIONS`
requests carrying `Access-Control-Request-Method` get 403. `create_app()` no longer defaults to a
wildcard; `allow_origins` is an explicit opt-in and is rejected together with the gate.

## 4. Wire contract (for the launcher)

### 4.1 Process start and the hand-off record

Environment: `AGENTIC_OS_HANDOFF=stdout` or `AGENTIC_OS_HANDOFF=fd:<n>` (n is an inherited, writable
file descriptor), `PROJECTS_PORT=0` (recommended: the sidecar binds first and reports the real port;
the default without it is 8787), optional `PROJECTS_BASE_PATH`.

The sidecar binds `127.0.0.1` only (a non-loopback `PROJECTS_HOST` is refused in this mode), starts
listening, then writes exactly one ASCII JSON line to the channel. The line is written as **bytes** and
ends in a single `\n` (never `\r\n`, even on Windows; a launcher should still tolerate a trailing `\r`):

```json
{"v":1,"proto":"agentic-os-local-capability/1","event":"ready","host":"127.0.0.1","port":50123,"pid":4242,"base_path":"","secret":"<43 chars base64url>"}
```

`launch_code` (43 chars base64url) and `launch_code_ttl` (60) are **optional fields**. In launcher mode they
are omitted by default, because a launcher that mints a fresh code for every open (4.4) does not use the
first one and an unused code would hold one of the 8 outstanding-code slots for its lifetime. Set
`AGENTIC_OS_HANDOFF_LAUNCH_CODE=1` in the sidecar's environment to have them included (the code is then
single use and valid `launch_code_ttl` seconds from the moment the line is written). A launcher must
accept the record with or without these two fields and must ignore them if it mints its own codes.
Required fields: `v`, `proto`, `event`, `host`, `port`, `pid`, `base_path`, `secret`.

* `secret`: 32 random bytes, base64url without padding. The launch secret. Held in memory by the sidecar
  and the launcher only. It never appears on a command line, in a URL, in a log, on disk, or in an
  HTTP message (the handshake proves possession with an HMAC).
* With `stdout`, the line is the first thing on stdout, the banner moves to stderr and uvicorn's access
  log is disabled, so stdout carries nothing else of interest. The launcher must read the line into
  memory and MUST NOT forward it to its own logs, crash reports, or the UI.
* On failure the sidecar writes `{"v":1,"event":"error","code":"bind_failed","detail":"..."}` (no
  secret) and exits 1; configuration errors exit 2 with a message on stderr. If the port is already
  taken (for example by a stale sidecar), the launcher sees `bind_failed` and must not adopt whatever
  is listening there.
* `AGENTIC_OS_HANDOFF` combined with `AGENTIC_OS_LOCAL_CAPABILITY=off` is refused (exit 2).

### 4.2 Handshake (the launcher authenticates the sidecar)

```
POST /api/local/handshake            Content-Type: application/json
{"client_nonce": "<22..86 base64url chars, fresh random per call>"}

200 {"v":1,"proto":"agentic-os-local-capability/1",
     "proof":"<base64url(HMAC-SHA256(secret, "agentic-os-handshake-v1\n" + port + "\n" + client_nonce))>",
     "server_nonce":"<22 base64url chars>","expires_in":30}
```

The key is the raw 32 secret bytes (base64url-decoded). `port` is the decimal port the launcher
connected to; `client_nonce` is used as the ASCII string that was sent. The launcher MUST recompute the
proof and compare in constant time before doing anything else; on mismatch it kills what it spawned,
reports the sidecar as untrusted, and never opens the browser. This is what makes a stale or foreign
process on the port unadoptable: it cannot know the secret that this launch's sidecar generated.

### 4.3 Opening the UI: a sign-in transaction, not a credential, in the URL

The browser has to arrive at the sidecar origin itself (same origin as the API); an app-bundled page on another origin (for
example a `tauri://` origin) cannot call the API, by design, so the launcher does not load the sidecar into its own webview.
The launcher opens

```
http://127.0.0.1:<port><base_path>/#tx=<transaction id>
```

**Nothing in that URL can sign anyone in.** The transaction id is not a secret: it is expected to end up in the opener's
command line, in system logs (on Ubuntu 24.04 the system bus logs Firefox's command line when Firefox activates a system
service, and journald attaches it as `_CMDLINE` to any line Firefox logs) and in the browser's history. The owner's rule
(release 0.1.12): logged non-secret transaction identifiers are acceptable; logged bearer credentials that can establish a
session are not. No redeemable credential is ever placed in a URL, a process argument, a log, the browser history or the
clipboard by the launcher or the page.

How the page is signed in (`agentic_os/local_capability.py`, `agentic_os/local_capability_shim.js`,
`deploy/launcher/src-tauri/src/capability.rs`, `main.rs::open_ui`):

1. **The launcher opens a transaction.** After the verified handshake (4.2) it calls `POST /api/local/signin` with
   `X-Launcher-Proof = HMAC(secret, "agentic-os-signin-v1\n" + port + "\n" + server_nonce)` and gets
   `{"tx": "<22 chars>", "expires_in": 60}`. Only the holder of the launch secret can open one. At most 8 live transactions.
2. **The launcher opens the URL** with the id in the fragment (4.3.1 says how, per platform). If the OS opener reports a
   failure, the launcher revokes the transaction at once (`POST /api/local/signin/revoke`, proof bound to the id): no request
   can be approved through it any more, and every request that already named it is denied (after a failed launch no browser of
   the person's got the address). If the revoke itself does not get through (3 attempts, 4.7), the window says so and points
   at **Deny all waiting**. A `Started` open (no answer) is left alone: the browser may be on its way.
3. **The page commits to a secret of its own.** The shim removes the fragment from the address bar first
   (`history.replaceState`), then makes a 256-bit random **verifier** with `crypto.getRandomValues`, keeps it in a closure
   variable (never in storage, a URL or the DOM), and sends `POST /api/local/claim {"tx": id, "challenge":
   base64url(SHA-256(verifier))}` (PKCE S256; `http://127.0.0.1` is a secure context, so Web Crypto is available).
4. **The sidecar looks up every request's connection** (`agentic_os/local_peer.py`, below). A request whose TCP connection
   belongs to **another** OS account is refused outright (403 `another_account`): it is not stored, does not count as a request
   for the transaction and never reaches the person. The request is approved without asking only when ALL hold:
   * the transaction is live (60 s) and not revoked;
   * this is the first request that names it;
   * the connection belongs to the same OS account as the sidecar.

   Otherwise (the lookup cannot tell, the transaction was used, expired or revoked, or the page has none) the request **waits for
   the person**. The answer is `{"claim": "<id>", "state": "approved"|"pending", "code": "ABC-DEF", "expires_in": 120}`. `code` is
   a 6-character display code (alphabet without 0/O/1/I/L, about 8.9 × 10^8 values), unique among the waiting requests, and is
   shown **only by the page that made the request**.
5. **Concurrent requests fail closed.** A second request that names the same transaction is never approved by its connection,
   and it takes the first request's automatic approval away if that one has not been collected yet: both then wait for the
   person, and the launcher window says that more than one page used the link it opened. The sidecar never silently picks one.
   (A first request that was approved and collected before the second arrived keeps its session: at that moment it was the only
   request, and from this account.) A transaction holds at most 4 waiting requests: a newer one pushes out the transaction's own
   oldest (that page learns its request is gone and can ask again).
6. **The page collects the session with its verifier**: `POST /api/local/claim/redeem {"claim", "verifier"}`. The sidecar checks
   `SHA-256(verifier)` against the commitment in constant time. 200 gives the session of 4.5 (the same body as the launch-code
   exchange); 202 `{"state":"pending"}` means the person has not decided yet (the page asks again every 1.5 s while the request
   lives, 120 s); 401 `sign_in_denied` / `sign_in_invalid` ends it. A wrong verifier burns the request. A request is collected
   at most once (the check and the removal happen under one lock: of concurrent redemptions, one wins).
7. **The person approves by typing their page's code into the launcher window (device-flow style).** While its control plane
   runs, the launcher asks `POST /api/local/signin/requests` every 2 s (launcher proof, context `agentic-os-signin-list-v1`); the
   answer is only `{"waiting": n, "contested": bool}`: **no codes and no request ids**. The window says how many pages wait (and,
   when contested, that one of them is not the person's) and offers a field "Code shown on your browser page", **Sign in** and
   **Deny all waiting**. Sign in is `POST /api/local/signin/decide {"code": "ABC-DEF", "decision": "approve"}`, normalised on both
   sides (case, spaces and the dash do not matter), with a proof bound to the code and the decision (context
   `agentic-os-signin-decide-v1`); it approves the waiting request whose page shows that code, or nothing (`decided: 0`).
   Deny all is `{"code": "*", "decision": "deny"}`; there is no approve-all. Because the window never shows a code, nobody else's
   request can be put in front of the person to approve: another party would have to make the person's own page show its code.
   A denied request leaves the waiting set at once (it no longer takes a slot); its page learns it was denied. The page then
   collects its session as in 6.
8. **A page without a transaction** (the plain address typed or pasted, a bookmark, a new tab, a page opened after the
   transaction expired) shows the sign-in panel with "Ask the app window to sign this page in". The button sends a claim without
   `tx`, which always waits for the person (7). This replaces the earlier "one-time sign-in link": the launcher window shows the
   app's plain address (no secret) to open by hand, and Copy copies only that address.
9. **Stop** ends the sidecar process, and with it every transaction, request and session: they live in its memory only.

The peer check (`agentic_os/local_peer.py`) answers `True` (the peer socket belongs to this account), `False` (another account)
or `None` (could not tell). Only `True` approves anything; it never raises, and every failure is `None`:

| System | How | When it cannot tell |
|---|---|---|
| Linux (deb, AppImage) | `/proc/net/tcp` and `tcp6`: the socket whose local end is the browser's address and port and whose remote end is the sidecar's; its `uid` column. | The strict snap: AppArmor denies `/proc/<pid>/net/tcp` (and seccomp denies the `sock_diag` netlink socket) unless `network-observe` is connected, which this snap does not plug. Measured on Ubuntu 24.04 with snap revision x2: `Permission denied`. So **in the snap every sign-in is approved by the person** in the launcher window. |
| macOS (Developer ID) | libproc: the processes of this account (`proc_listpids(PROC_UID_ONLY)`) and their TCP sockets (`proc_pidfdinfo(PROC_PIDFDSOCKETINFO)`), matched on both addresses and ports. Another account's processes are not listed, so a match is proof. | A sandboxed build (Mac App Store) cannot inspect other processes: the person approves. |
| Windows | `GetExtendedTcpTable(TCP_TABLE_OWNER_MODULE_CONNECTIONS)` gives the owning process of the browser's socket and when the socket was made (`liCreateTimestamp`); the process must have started no later than that (`GetProcessTimes`), so a process id reused after the socket's creator exited is not taken for the owner; its token's user SID is compared with the sidecar's (`EqualSid`). | A process that cannot be opened with `PROCESS_QUERY_LIMITED_INFORMATION`, a socket without a creation time, or a process that started after the socket: the person approves. Whether Windows fills `liCreateTimestamp` for browser connections is to be confirmed by the Windows real-build audit (if not, every Windows sign-in needs the typed code). |

| Threat | What it gets |
|---|---|
| Another OS account (including a member of `adm` / `systemd-journal` reading the id from a log, or `/proc/<pid>/cmdline` of the opener) | Where the lookup names its account (deb, AppImage, Windows): refused outright, and the person's page is unaffected. Where it cannot (strict snap; macOS lists only this account's processes, so another account's connection is "cannot tell"): its request waits, but the window never shows its code, so the person cannot be steered into approving it; if it named the transaction, the person's own page also waits and the window says that one of the pages is not theirs. It can never collect a session without the person typing its code, which only its own page shows. |
| The id replayed later, from a log or history, even by this account | The transaction was used (or expired, or was revoked): the request waits for the person. |
| A request without the verifier, or with a wrong one | Nothing; a wrong verifier burns the request. The verifier never leaves the page except in the one redeem request, over loopback, in a POST body. |
| A web page on another origin | Refused before any of this: Origin, `Sec-Fetch-Site`, JSON-only bodies, no CORS (section 3). |
| Delayed browser start | Fine while the transaction lives (60 s). Later, the page's request waits for the person (8). |
| Failed browser launch | The transaction is revoked and every request that named it is denied (2); a revoke that does not get through is reported in the window. |
| Too many waiting requests (any local process the lookup cannot name can make them) | At most 8 wait at a time (120 s each). A request for a live transaction always gets in: it pushes out the transaction's own oldest past 4, and otherwise the oldest request of other transactions or of none. So a flood cannot keep the page the app just opened from being listed or from contesting a request that raced it, but a party that keeps naming the same transaction can keep pushing the page's request out, and a page without a transaction is refused (429, and told to press **Deny all waiting**) while 8 wait; Deny all frees every slot at once and a flooder can refill them. This is a denial of service only (no session, nothing weaker offered). In the snap it is open to any account that reads the id from the opener's `/proc/<pid>/cmdline` (`snapctl user-open <url>`) or a log; **Stop** and **Start & open** again ends it. |
| A page on a stale port (after a restart the app listens on a new port; a restored tab still points at the old one, which another account may have bound) | That page can show the code of its owner's request to the real app. The page and the window both name the exact origin (`http://127.0.0.1:<port>`): the window's field says to type only a code from a page at that address. A person who types a code from a page at another port approves whoever made that request. |
| The window's list changing under the pointer | Nothing to click on: the window shows a count and a text field, never per-request buttons. |
| Same-user malware | Out of scope (section 2): it can read the launcher's memory and the browser's storage, and its connections are this account's. |

Residuals: the transaction id is in logs and history by design (not a credential). A process of the same account that sees
the id in time can claim it first; it is then the only request and its connection is this account's, so it is approved: that is
the same-user boundary of section 2. The same holds for a forwarder of this account that another account can reach (`socat`,
`ssh -L` with `GatewayPorts`, a development proxy): its connection is this account's, so a replayed id that arrives through it
first is approved; running such a forwarder is running code that acts for this account. A web page on another origin, or a page another
account serves on a stale `127.0.0.1` port, could draw something that looks like the sign-in panel and show a code of its
author's request; typing a code from any page other than one at the exact address the window names approves whoever made that
request. A proxy running as another account (for example an interception proxy running as SYSTEM) that carries the person's
own loopback traffic makes their requests "another account" (403): the page says why. Every request's connection is looked up
(a few milliseconds; a malformed request is refused before the lookup); the lookup is not throttled beyond that. Nothing else
is accepted.

### 4.3.1 How the URL reaches the browser, per platform

* **Linux (deb, AppImage, snap; SNAP-B1).** The browser is given the URL itself: inside the snap with
  `/usr/bin/snapctl user-open <url>` (snapd's user session agent opens it with the host's default browser; no portal and no file
  access needed; the snap no longer stages `xdg-utils`, whose `xdg-open` shadowed the base's `exec snapctl user-open`), elsewhere
  `xdg-open <url>`. A redirect file cannot work there: the Firefox snap's confinement does not let it read a hidden folder of the
  home directory or another snap's directory. "Inside the snap" means this app's snap: `$SNAP_NAME` is `railsapps` or the
  executable is under `$SNAP` (a program started from another snap's terminal, VS Code's for one, inherits that snap's `$SNAP`).
* **macOS (Developer ID) and Windows.** The OS opener gets only the path of a private redirect page `open-<128 random bits>.html`
  in `<app_cache_dir()>/launch/` (a real, owner-checked 0700 directory; the file is created exclusively with mode 0600, holds
  `location.replace("<URL>")`, a `no-referrer` policy and a CSP; deleted after 60 s, swept after 120 s, and on exit; deleted at
  once if the opener fails). With a non-secret id this is no longer a credential control; it is kept because it is the tested
  path on those systems.
* **Mac App Store flavour.** No file and no process: the URL goes to LaunchServices (`NSWorkspace openURL:` on the main thread).
* Every URL is refused unless it is exactly what `capability::launch_url` builds (`launch_url_ok`: `http://127.0.0.1:`, a port, a
  checked base path, `/#tx=` and 16-64 base64url characters), so it cannot be read as an option and is inert in HTML and
  JavaScript. A linked app's address is opened the same way but must pass `link_url_ok`; each kind of open accepts only its
  own shape.
* The opener's input, output and errors go to `/dev/null` (they repeat the address), and its exit status is waited for up to
  5 s. The window says "opened in your browser" only when the opener reported success; otherwise it says what happened and
  shows the app's plain address, with the sign-in requests below it.

`legacy_service_warning` (launcher command, shown in the launcher window): after a start, the launcher makes a
best-effort probe of the OLD fixed port 8787 with one unauthenticated `GET /api/projects`, bounded to 300 ms. A
200 with a JSON body means a v0.3.2 sidecar (orphaned by the old launcher) is still serving an unauthenticated API
there; the launcher then shows a warning text and nothing else: it never adopts, contacts further, or stops that
process. Nothing listening, 401/403/404, a slow peer or a non-JSON body gives no warning. The new sidecar uses an
OS-chosen port and cannot collide with it.

### 4.4 Minting a launch code (tools and tests; the launcher no longer does)

The launcher signs browsers in with transactions (4.3) and never mints a launch code. The mint endpoint stays for tools that
hold the secret (the acceptance harnesses) and is authenticated the same way as the sign-in operations.

```
POST /api/local/handshake  {"client_nonce": ...}      -> server_nonce          (as 4.2)
POST /api/local/launch-code                           Content-Type: application/json
     X-Launcher-Proof: <base64url(HMAC-SHA256(secret, "agentic-os-mint-v1\n" + port + "\n" + server_nonce))>
     {"server_nonce": "<from the handshake>"}
200  {"v":1,"launch_code":"<43 chars>","expires_in":60}
```

The challenge (`server_nonce`) is single use and expires after 30 s; it is burned on every attempt,
right or wrong, so a failed proof cannot be retried against the same challenge.

Pinned test vectors (key = bytes `00 01 ... 1f`, port 8787):
`HMAC("agentic-os-handshake-v1\n8787\nAAAAAAAAAAAAAAAAAAAAAA") = XrELUoD7WHe1e8IgKZZYoltOOKdPcPN3PR-qWdhqCeY`,
`HMAC("agentic-os-mint-v1\n8787\nBBBBBBBBBBBBBBBBBBBBBB") = JYxsI49qlI_AzpnZPgZwDLjyQLNRgueAarKpIxB19VQ`
(both base64url, no padding; asserted in `test_proof_test_vector_for_the_rust_side`).

The sign-in operations of 4.3 use the same construction, one context per operation and the operation's target on extra lines:
`HMAC(context + "\n" + port + "\n" + server_nonce [+ "\n" + tx] [+ "\n" + code + "\n" + decision])`. A target that is not
well formed (a `tx` that is not 1-64 base64url characters, a code that is not a display code or `*`, `*` with `approve`, any
other decision) is refused as a failed proof before any HMAC is computed. Pinned vectors (same key,
port 8787, `server_nonce` = 22 × `C`):
`agentic-os-signin-v1` = `Dt_l4nkRFVv6jMT6NQt6w104CsJnNWxWOdExn7QmIdY`,
`agentic-os-signin-list-v1` = `xQgotXBO4LBIiRX_hsLEqYExIDL12raEXVNhKFzTTTE`,
`agentic-os-signin-revoke-v1` with tx = 22 × `T`: `8isUNorzXT13NKOiIkcpzgt2zCMwBlDAgBtohe4OPGs`,
`agentic-os-signin-decide-v1` with code `ABC-DEF` and `approve`: `znmPFvDUbpQIp49v4qxlksXZadVnESFKq7S5GmJ0ass`
(asserted in `tests/test_local_signin.py` and `capability.rs::pinned_signin_vectors`).

### 4.5 Session endpoints (used by the UI script; the launcher normally does not call them)

| Request | Result |
|---|---|
| `POST /api/local/session`, `Content-Type: application/json`, `{"code": "<launch code>"}` | 200 `{"v":1,"session_token":"...","session_header":"X-Agentic-Session","csrf_token":"...","csrf_header":"X-Agentic-CSRF","expires_in":86400}`. No `Set-Cookie`. |
| `GET /api/local/session` (header `X-Agentic-Session`) | 200 `{"v":1,"csrf_token":"...","expires_in":N}` (so a reload of the same tab recovers the CSRF token). Without a valid session header: 401, nothing is handed out. |
| `DELETE /api/local/session` (session header + CSRF header) | 200, session dropped |
| `POST /api/local/claim`, `{"tx": "<id or empty>", "challenge": "<base64url SHA-256 of the page's verifier, 43 chars>"}` | 200 `{"v":1,"claim":"<32 chars>","state":"approved"\|"pending","code":"ABC-DEF","expires_in":120}`; 400 `bad_request` when the challenge is malformed; 403 `another_account` when the connection belongs to another OS account; 429 `too_many_requests` when 8 requests already wait (or the transaction already has 4) (4.3). |
| `POST /api/local/claim/redeem`, `{"claim": "...", "verifier": "<43-128 base64url chars>"}` | 200 with the same body as the launch-code exchange above; 202 `{"v":1,"state":"pending"}`; 401 `sign_in_denied` (the person denied it) or `sign_in_invalid` (unknown, expired, already collected, or a wrong verifier, which also burns the request). |

The session is a header credential, not a cookie. The server never sets a cookie and never reads one.
`session_token` is 32 random bytes (base64url) held server-side only as a SHA-256 digest; it is bound to the
exact `Host` (`127.0.0.1:<port>`, `localhost:<port>`, ...) it was established on, and a request with a
different or missing `Host`, a missing header or more than one `X-Agentic-Session` header is 401. It lives
24 hours at most. Every authenticated request carries `X-Agentic-Session: <session_token>`; every
state-changing request (any method other than `GET`/`HEAD`) also carries `X-Agentic-CSRF: <csrf_token>`
(kept as defence in depth: both are non-simple headers a cross-site page cannot send without a preflight,
which is refused). The UI script keeps the token in `sessionStorage` and adds both headers to all
same-origin `/api/` fetches. At most 16 sessions, 8 outstanding launch codes, 8 live sign-in transactions and 8 waiting
sign-in requests exist at a time (oldest evicted, except as 4.3 says for waiting requests). Consequences, all by design: a
browser address-bar navigation to `/docs` or `/openapi.json` cannot carry the header and gets 401 (use a client that sets it); a
reload of the same tab keeps the session; a new tab, a bookmarked URL or a restored session signs in by asking the launcher
window (4.3, step 8) or by pressing **Start & open** again; a hand-started `serve` user opens the stderr URL again (restart
`serve` if its 300 s code has expired).

### 4.6 Error codes

All errors are `{"error":{"code":"...","message":"..."}}` with `Cache-Control: no-store`.

| Status | `code` | Meaning |
|---|---|---|
| 400 | `invalid_host` | `Host` missing, duplicated, or not `127.0.0.1:<port>`, `localhost:<port>`, `[::1]:<port>` (or a configured extra host) |
| 400 | `bad_request` | malformed or oversized (over 4 KiB) JSON, or a bad nonce |
| 401 | `auth_required` | no valid session (also for unknown paths) |
| 401 | `invalid_launch_code` | wrong, expired, or already used code (not distinguished) |
| 401 | `invalid_proof` | unknown or expired challenge, or wrong launcher proof (mint and sign-in operations) |
| 401 | `sign_in_denied` / `sign_in_invalid` | redeem: the person denied the request / unknown, expired or collected request, or wrong verifier |
| 403 | `origin_not_allowed` | `Origin` present and not exactly `http://<Host>` (includes `null`) |
| 403 | `fetch_site_not_allowed` | `Sec-Fetch-Site` is `cross-site` or `same-site`, or `none` on a non-`GET`/`HEAD` |
| 403 | `cors_not_supported` | a CORS preflight |
| 403 | `csrf_invalid` | state-changing request without the right `X-Agentic-CSRF` |
| 405 | `method_not_allowed` | wrong method on a `/api/local/*` path |
| 415 | `unsupported_media_type` | `/api/local/*` POST without `Content-Type: application/json` (a cross-site form cannot send it) |
| 403 | `another_account` | `POST /api/local/claim`: the browser's connection belongs to another OS account |
| 429 | `too_many_requests` | `POST /api/local/claim`: 8 sign-in requests already wait, or the transaction already has 4 |
| 429 | `rate_limited` | the failure budget of that endpoint is spent (10 failures in 60 s) and the attempt did not present a correct credential; `Retry-After` seconds. See 4.7. |

Failures counted for the limit are only those that pass the Host/Origin/fetch-site checks, so a web page
cannot lock the user out by spamming the endpoint cross-origin.

### 4.7 Rate limits and what a launcher does on 429

Two failure budgets of 10 FAILED attempts per rolling 60 s each (global: loopback has one client address):

| Endpoint | Counts as a failure | When the budget is spent |
|---|---|---|
| `POST /api/local/session` (the UI script's exchange) | wrong/expired/used code, malformed body | a request with a correct, unexpired, unused code is still served; a failing one gets 429 (and is not counted again) until the window passes |
| `POST /api/local/claim/redeem` (shares the exchange's budget) | unknown request or wrong verifier | pending, approved and denied answers are never throttled; a failing one gets 429 |
| `POST /api/local/launch-code` (the launcher's mint) and the four sign-in operations (share one budget) | wrong proof, unknown/expired challenge, a malformed target (4.4), malformed body | a request whose proof is **correct** is still served; a failing one gets 429 (and is not counted again) |

`POST /api/local/handshake` is not rate limited (it has no secret to guess; its state is capped at 16
live challenges of 30 s, oldest evicted). The budgets are independent: noise on the exchange endpoint
cannot block the launcher. `POST /api/local/claim` has no failure budget; its state is capped instead (4.3). Successful requests never count. A launcher's own attempts count only when
they fail, so a launcher that follows 4.2 to 4.4 (fresh handshake immediately before each mint, proof
computed correctly) never trips the limit by itself. It can only see a 429 or a `401 invalid_proof` on the
mint when its challenge expired or was evicted (more than 30 s between handshake and mint, or another
local process flooded `/handshake`) or when something else is answering.

What the launcher does:

1. Trust comes only from verifying the HMAC in the handshake (4.2); a 429 is never evidence of an attack
   and never evidence of trust. Do not treat a 429 as "untrusted sidecar" and do not kill the sidecar for it.
2. On `429` or `401 invalid_proof` from `/api/local/signin` (or the mint) after a verified handshake: wait
   `min(Retry-After, 5)` seconds (or 0.25 s, 0.5 s, 1 s on a plain 401), then repeat the whole
   handshake (new `client_nonce`, verify the proof again) and mint. At most 3 attempts per user action.
3. If all attempts fail, report "the local service is busy" and do not open the browser; do not fall back
   to a URL without a transaction or any unauthenticated path. (The window still lists waiting requests, so a page opened by
   hand can be approved.)
4. A handshake whose proof does not verify is different: that is the stale/foreign-process case (4.2) and
   is final for that process.
5. 429 on `/api/local/session` concerns the browser, not the launcher, and cannot lock the user out: a
   correct code is served even while the budget is spent, so other local processes cannot deny sign-in
   by sending bad codes (reviewer finding SR-04). The throttle only slows guessing, which is already
   infeasible against 256-bit codes.
6. Expiry (codes, challenges and sessions) is checked on two clocks, the monotonic clock and the wall
   clock, and a credential is dead as soon as either passes its deadline. The monotonic clock stops while
   a laptop sleeps (macOS), so the wall clock closes that gap; a backward wall-clock jump cannot extend a
   lifetime (the monotonic bound still holds); a forward jump only fails closed (open again from the
   launcher) (SR-08).

## 5. Standalone `serve` (no launcher)

Without `AGENTIC_OS_HANDOFF`, `serve` prints on stderr (ASCII only):

```
ReDevOps Projects - UI + API on http://127.0.0.1:<port>
Open this one-time URL in your browser (single use, expires in 300 s; the part after # never leaves your browser):
  http://127.0.0.1:<port>/#lc=<code>
```

The secret is not emitted in this mode. Opening `http://127.0.0.1:8787/` by hand without the code loads
the UI but every API call answers 401 (and a second tab or a bookmark of the printed URL has no session
either: the session lives in the first tab's `sessionStorage`); the shim shows a sign-in panel telling the user to use the printed URL.
This is a breaking change for people who started `serve` and typed the address. If a code expires,
restart `serve`.

Environment: `PROJECTS_HOST`, `PROJECTS_PORT` (`0` for a free port), `PROJECTS_BASE_PATH`,
`PROJECTS_ALLOWED_HOSTS` (extra exact `Host` values for a deliberate non-loopback or proxied deployment),
`AGENTIC_OS_LOCAL_CAPABILITY=off` (explicit opt-out for a server-hosted deployment with its own edge
controls; prints a warning; refused with `AGENTIC_OS_HANDOFF`; the wildcard CORS stays removed).
With the gate off the server declares nothing about its front, so route policies are enforced; state
`AGENTIC_OS_BEHIND_PROXY=1` (something forwards to it) or `=0` (nothing does) yourself
(`docs/SECURITY_MODEL.md`, "Route-policy enforcement does not wait for the profile").

## 6. What was and was not changed in the vendored UI

The vendored bundle (`agentic_os/projects_ui/`) is **not modified**. The bundle has two `fetch` call
sites (a GET helper and a POST helper, both same-origin, no auth header, no `window.open`, no
`localStorage`). `index.html` is served by a route that injects one tag,
`<script src="/local-capability-shim.js"></script>`, as the first child of `<head>` (a plain script, so
it runs before the deferred module bundle). The shim (`agentic_os/local_capability_shim.js`, no eval, no
inline script) signs the page in through a transaction (`#tx=`, 4.3) or, for `serve` and containers, exchanges `#lc=`, and wraps
`window.fetch` for same-origin `/api/`
requests (waits for the exchange, keeps the session token in `sessionStorage`, adds `X-Agentic-Session` and `X-Agentic-CSRF`, sends no cookies). Because the
injection happens at serve time, `scripts/build_projects_ui.sh` and `$PROJECTS_UI_DIR` need no change.

The CSP applied to every response is `default-src 'none'; script-src 'self'; style-src 'self'
'unsafe-inline'; img-src 'self' data:; font-src 'self' data:; connect-src 'self'; base-uri 'none';
form-action 'self'; frame-ancestors 'none'; object-src 'none'` (with `X-Frame-Options: DENY`,
`X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Cross-Origin-Opener-Policy` and
`Cross-Origin-Resource-Policy: same-origin`). `style-src 'unsafe-inline'` is kept because the UI sets
inline styles; scripts have no `unsafe-inline` or `unsafe-eval`. Verified: static scan of the bundle (no
eval/inline script/external URL) and OBSERVED in headless Chromium 1248 (`chrome-headless-shell`) that
the UI loads, exchanges the code, calls the API and renders the project data with no CSP violation.
Side effect: the Swagger UI at `/docs` and ReDoc load scripts from a CDN, which this CSP blocks; they
are not usable in a browser (the JSON at `/openapi.json` is, with a session).

## 7. Residual risks and limits (read these)

Folder registration on the desktop uses an authority of the sidecar's own that the validated session can use for that purpose only: see [DESKTOP_SOURCE_REGISTRATION.md](DESKTOP_SOURCE_REGISTRATION.md) for the routes, the folder policy, the audit and what it does not protect.

1. **Same-user malware is out of scope.** A process running as the same OS user can read the launcher's
   memory (the secret), the browser's `sessionStorage` or memory (the session), or attach to the sidecar.
   The capability only raises the bar against web pages, other users, and stale processes.
2. **Session token in `sessionStorage` instead of a cookie (owner decision SR-02, implemented).** Cookies
   are not port-scoped: a browser sends a `127.0.0.1` cookie to every server on that host, whatever the
   port, so a hostile local server on another port that the user browses to received the session cookie
   and could replay it (the previous design, reproduced by the reviewer in a real browser). The session is
   now a header token that script in the UI origin keeps in `sessionStorage` (origin-scoped including the
   port) and no cookie exists. Costs: (a) the token is readable by script running in the UI origin (the
   CSP forbids inline script and the bundle has no app-level HTML injection, but an XSS in the UI would
   read it; with a cookie `HttpOnly` would have hidden it from script); (b) a reload of the same tab keeps
   the session, a new tab, a bookmarked URL or a restored browser session needs a fresh launch code from
   the launcher, and a standalone user re-opens the stderr URL; (c) browser address-bar navigation to
   `/docs` or `/openapi.json` gets 401. Revert path: restore the `Set-Cookie`/cookie read in
   `local_capability.py` (the previous commit), accepting the cross-port cookie exposure. The user-visible consequences and the sanctioned workarounds are listed in section 9.
3. **Plain HTTP on loopback.** The session token and the CSRF token travel over plain HTTP on the
   loopback interface; a local user with packet-capture privileges on loopback (root) could read them.
   Not mitigated.
4. **An authenticated session is fully powerful (KC-03 residual, accepted for R0-prime; reviewer finding
   SR-05).** The gate decides who may call the API; it does not restrict what an authorised call does.
   `POST /api/sources/confirm` walks any folder the sidecar user can read (`os.walk`, up to 100,000
   files per call, `~` expanded) for a caller holding a session. Observed behaviour in the frozen build
   (reviewer, with a session): it returns the folder name, whether the path is a folder, the count of
   discovered and eligible files (pdf, docx, md, text, csv) and a hash of the sorted (relative path, size)
   set; no file names and no contents (the indexer is a counting stub and `redevops-rag` is not
   included); `/etc` reported 235 files; `kind=database` answers "pending" and `kind=cloud` fails with
   500. So it is an existence and size-profile oracle and an I/O and CPU lever, not a content leak today;
   the risk grows if a real indexer or connector is enabled. Upstream's later KC-03 added an
   allow-listed-roots rule (`PROJECTS_SOURCE_ROOTS`); it is NOT part of R0-prime and no such mechanism
   exists here. A session is obtainable only by the paths in this document (a sign-in request approved by its connection or
   by the person in the launcher window, a launch code), not by a web page.
5. **The hosted-OAuth callback cannot work through the gate.** `GET /api/apps/connect/callback` is
   reached by a cross-site redirect from the provider and cannot carry the session header, and
   `Sec-Fetch-Site` is `cross-site`, so it answers 401/403. Not exercised in R0-prime (no hosted OAuth
   app is configured in the sample project).
6. **The agent gateway needs a session too.** An external agent client cannot use the gateway
   (`AGENT_GATEWAY_TOKEN`) on a gated sidecar without a session; the gateway bearer alone is not enough.
7. **Sign-in transactions (launcher) and launch codes (`serve`, containers).** The launcher's URL carries only a transaction id
   (4.3), which may be in the opener's command line, the system log (for example the D-Bus activation line and journald's
   `_CMDLINE` field on Ubuntu) and browser history; it is not a credential. Approval without asking rests on the peer check:
   (a) where the check cannot answer (the strict snap; a sandboxed Mac App Store build) every sign-in needs the person's
   approval in the launcher window, which is a usability cost, not a gap; (b) a process of the same account that reads the id
   in time can claim it first and be approved, which is the same-user boundary of item 1; (c) the person approves by typing the code
   their own page shows, and the window never shows a code (4.3, step 7), so it cannot be steered into approving another
   party's request; typing a code shown by anything other than a page at the exact address the window names (a lookalike page
   on another origin, or another account's page on a stale port) approves whoever made that request; (d) a forwarder of this account reachable by another account makes that
   account's connections look like this one's (4.3, residuals).
   Launch codes (`#lc=`, 43 characters, single use) remain only where no launcher holds the secret: `serve` prints one on
   stderr (item 10) and tools mint them (4.4). A launch code IS a credential for 300 s (or 60 s) and until used: that path is
   unchanged by the transaction design and is outside the owner's 0.1.12 rule for the desktop apps.
8. **Availability, not secrecy.** A local process cannot lock the user out of signing in (a correct code
   is served while the failure budget is spent, 4.7) and cannot block the launcher's mint or sign-in operations (4.7), but it
   can flood `/handshake` to evict a live challenge, which the launcher handles by retrying (4.7). It can also keep 8 sign-in
   requests waiting (any local process the lookup cannot name can make one): a page the launcher just opened is still listed
   (it pushes the oldest out) but can itself be pushed out by a party that keeps naming its transaction; a page without a
   transaction is refused (and told to press **Deny all waiting**) until one expires (120 s) or the person denies them all,
   which frees every slot at once and can be refilled. In the snap any account that reads the transaction id from the
   opener's command line can do this; Stop and Start ends it. The window's 2 s list request can be
   starved by the same `/handshake` flood (one attempt per poll); the count then lags, typing a code still works (3 attempts). A
   client that stalls mid-request is cut off: a request body that stops for 10 s is aborted, `serve` waits
   at most 2 s for in-flight requests on shutdown (`timeout_graceful_shutdown`, so the launcher's 3 s grace
   is enough and the PyInstaller bootloader is not left to a SIGKILL), idle or half-sent connections are
   closed after 5 s (`timeout_keep_alive`), and the soft descriptor limit is raised towards 4096 at start so
   a few hundred stalled connections cannot exhaust a 256-descriptor process (SR-06). A determined local
   flooder can still consume CPU and descriptors; this is not a defence against a local denial of service.
9. **Ungated surfaces have NO Host check (SR-09).** The module-level `app` (`uvicorn
   agentic_os.projects_api:app`), a bare `create_app()` and `AGENTIC_OS_LOCAL_CAPABILITY=off` build the app
   without the gate, and therefore without the Host allowlist, the Origin check and the session
   requirement. They are for hosted deployments that put their own controls in front (their own
   authentication and Host/TLS handling) and MUST NOT be used on a desktop: on a desktop a DNS-rebinding
   page can read and write everything on them (reviewer: `Host: evil.example` answers 200, and a
   same-origin JSON POST reaches `/api/sources/confirm`). Wildcard CORS is gone there too, which stops the
   classic cross-site simple-request attack but not rebinding. The frozen sidecar's only server path is
   `serve()` (gated); the launcher strips the variable and `serve()` refuses `off` together with the
   hand-off.
10. **Standalone and Docker (SR-10).** The one-time URL, which contains the launch code, is printed on
    stderr, so it lands in terminals, supervisors and `docker logs`; it is dead after one use or 300 s.
    Standalone `serve` binds the fixed default port 8787, which a web page can probe (launcher mode uses an
    OS-chosen port). `Dockerfile.projects` (unchanged) runs `agentic-os-projects` on `0.0.0.0`: the gate is
    on, but `Host` must be `localhost` or `127.0.0.1` with the real in-container port, so a `-p 9000:8787`
    mapping or a host name needs `PROJECTS_ALLOWED_HOSTS`, the traffic is plain HTTP, and once the 300 s
    code is gone the only way to sign in is to restart the container. This is operationally breaking
    rather than a vulnerability.

## 8. Evidence levels

| Claim | Level |
|---|---|
| The anonymous cross-origin POST walks a folder on feeca065 | OBSERVED (audit; and in headless Chromium here) |
| The same page against the fixed sidecar is refused (preflight 403, POST 403) | OBSERVED (headless Chromium, real sockets) |
| Every route, docs, redoc, openapi, gateway needs the session; no CORS headers; Host/Origin/fetch-site/CSRF rules; single-use, expiry on two clocks, rate limit with correct-code bypass, concurrency; timing-safe primitives are used | OBSERVED by the test suite (`tests/test_local_capability.py`; real `serve` subprocesses for standalone and hand-off) |
| A hostile server on another 127.0.0.1 port receives nothing replayable (no cookie exists) | OBSERVED by test (simulated browser jar); a real-browser run is in the stage 3 report |
| A stalled request body does not block a graceful exit; 320 stalled connections do not break a 256-descriptor sidecar | OBSERVED by test on macOS arm64 (source run, not the frozen binary) |
| The UI works under the CSP (loads, exchanges, renders data) | OBSERVED in headless Chromium for the load path; the Sidekick POST path with the CSRF header is covered by the node-VM shim test and the TestClient flow, not by a real-browser click |
| macOS sleep behaviour of the two-clock expiry | STATIC plus fake-clock tests (no real sleep was performed) |
| The Windows socket option (`SO_EXCLUSIVEADDRUSE`) and Windows/WebView2/WKWebView behaviour of `sessionStorage` and the fragment | UNVERIFIED (not run) |
| The sign-in handover (4.3): no redeemable credential in the URL, argv, logs or history; the verifier binds the session to the page; another account is refused (where the system names it) or only reaches the person, who approves by typing the page's code; contested transactions, concurrent redemption, delayed start, failed launch (revoke denies its requests), expiry, Deny all, Stop | OBSERVED by `tests/test_local_signin.py` (26 tests, including a real uvicorn server and the real peer lookup on IPv4 and IPv6), the node-VM shim tests in `tests/test_local_capability.py`, the launcher-window browser tests, `cargo test` (pinned vectors, typed-code normalisation) and the real-sidecar test `real_sidecar_start_handshake_open_exchange_stop` on macOS arm64 (the libproc lookup approves this account's own connection) |
| The same, on a real Ubuntu 24.04 arm64 desktop (Lima VM, Xvfb + openbox), with a second local account `qa2` in `adm` and `systemd-journal` that watched every process's argv and claimed each launch URL it saw within milliseconds | OBSERVED (release 0.1.12 qualification of this change): **snap** built from the branch, `--dangerous`, with the Firefox snap: `/proc/net/tcp` and `tcp6` are DENIED by AppArmor, so every sign-in waits; `qa2` read the id from `snapctl user-open`'s argv and claimed first; the window showed "2 browser pages are waiting" and the contested warning, no codes; the person typed the page's code (lower case, with a space) and only that page signed in; `qa2` stayed pending and got `sign_in_denied` after Deny all. Failed launch (Firefox snap disabled): honest failure (exit status 1), the revoke went through (no warning), `qa2`'s claim only waited; Firefox started later on the plain address, Ask, typed code, signed in. **CI deb and AppImage arm64** (native-packaging run of the same head) with the Firefox snap and with the Firefox deb: signed in without a question (the `/proc` lookup names this account); `qa2`'s claim got 403 `another_account` every time. Replaying the logged id from history as `qa2` or as the owner: pending only. Journals (user and system): 0 lines with `#lc=`, 0 with a session token, verifier or `X-Agentic-Session`; `#tx=` ids appear (non-secret, accepted). Firefox history (both profiles): only `#tx=` and the plain address for every visit since the redesign build |
| The mas-flavour opener (4.3.1): the launch URL is checked by `launch_url_ok` and handed to `NSWorkspace openURL:`; no file is written and no process is started; the Docker and compose commands are not compiled in and not granted | OBSERVED for the code paths by `cargo test --features mas` and `tests/test_launcher_tauri_config.py` on macOS arm64 (the compiled capability, the handler list, the opener has no `Command` or file write). The real LaunchServices hand-off (no credential in any argv while the browser starts, and the browser's request without the fragment) is the ignored test `launch_services_open_puts_the_code_in_no_argv_and_the_browser_does_not_send_it`: NOT RUN, because it opens a browser tab. The App Sandbox, the signed Store build and App Data protection prompts are UNVERIFIED (M4/M5) |
| Open items: the real LaunchServices hand-off of the transaction URL and the libproc lookup inside a signed Developer ID build on macOS (the source sidecar's lookup is OBSERVED above); the sandboxed Mac App Store build (expected: every sign-in by typed code); Windows (whether `GetExtendedTcpTable` fills `liCreateTimestamp` for browser connections; if not, every Windows sign-in needs the typed code); amd64 desktops, KDE, Chromium-based browsers | UNVERIFIED here; listed for the per-artifact real-build audits |
| Timing safety beyond the use of `hmac.compare_digest` over fixed-length digests | STATIC (no timing measurement) |

## 9. Intentional limitations of the header-session design (R0-prime)

Decision 5 (2026-11-04): R0-prime keeps this design (session token in the UI tab's `sessionStorage`, sent as `X-Agentic-Session`, no cookie; section 7 item 2) and
documents its limits instead of weakening it. Each limit below is a consequence of the design, not a defect that a later patch fixes. For every one: what the user
sees, why, and the sanctioned way around it. A plain-language version for users is `docs/RUNNING_AGENTIC_APPS_LOCAL.md`.

What the user sees in every "no session" case: the page frame of the Projects UI may load (the static UI files are public), then the shim (`local_capability_shim.js`) replaces the dead shell with ONE sign-in panel (no rail, badges, "Loading..." or strip over a header; the shell root is hidden and inert, the panel is a `<main>` whose `<h1>` "Sign in from the Agentic Apps R0-prime window" takes focus). A `role="alert"` region says: "Not signed in to the local Agentic Apps service: this page has no session. Ask the Agentic Apps R0-prime window to sign it in with the button below, or go back to that window and press "Start & open"." Below it, a button "Ask the app window to sign this page in" sends a sign-in request without a transaction (4.3, step 8) and a `role="status"` line shows the request's display code ("Approve ABC-DEF in the app window") until the person decides. The sentence for people who started the server themselves ("If you started the server yourself (the serve command or a
container), open the one-time URL it printed in its output.") sits in a closed `<details>`, and a link "About and licences" points to the relative path `./about/`. No data is shown. A client that calls the API directly gets `401 auth_required`. The way back in: ask the launcher window (the button, then Approve in the window), press **Start & open** again, or, for a hand-started `serve`, open its one-time URL.

What the user sees when a signed-in tab loses the service (UIA-02): the vendored bundle has no error state and keeps "Loading..." on screen when the sidecar has stopped or a request fails. The shim therefore shows ONE `role="alert"` strip at the bottom of the window ("The local Agentic Apps service is not responding ... press "Start & open" to start it again and get a fresh link; this page cannot reconnect on its own", or "... returned an error (HTTP 5xx) ..."). It is non-blocking (focus is not moved, the shell is not hidden or inert, no controls, no new request: the shim has exactly five `origFetch(` call sites, the fifth being the sign-in requests of 4.3), it is removed when a later same-origin `/api/` request is answered below HTTP 500, it is not shown while the sign-in panel owns the page, and failures of other origins or aborted requests never raise it. Tests: `tests/test_local_capability.py` (node VM) and `tests/test_ui_service_notice_browser.py` (real Chromium, opt-in).

| # | Limitation | What it looks like to a user | Why (design) | Sanctioned way around it |
|---|---|---|---|---|
| L1 | **Bookmarks.** A bookmark of `http://127.0.0.1:<port>/` (or of the one-time URL) does not sign in. | Click the bookmark: the sign-in panel appears, or "connection refused" / a different local app if the launcher has since started on another port (launcher mode uses an OS-chosen port each start). A bookmarked launcher URL (`#tx=`) only reaches the person: its transaction was used or has expired, so the page's request waits for approval in the launcher window. A bookmarked `serve` URL (`#lc=`) is dead: the code is single use and lives 300 s. | No credential is ever in a URL the launcher opens, and none is persistent. | Press **Start & open** in the launcher (it also opens the right port), or press "Ask the app window to sign this page in" and approve its code in the window. |
| L2 | **Restored tabs.** A tab restored by the browser after a restart or "reopen closed tab". | Same sign-in panel, or a dead port. | `sessionStorage` belongs to one tab; whether a browser restores it for a restored tab differs by browser (UNVERIFIED here), and the server forgets every session when the sidecar stops, so a restored tab of an earlier run always fails. The session also ends after 24 hours at most. | Close the restored tab; press **Start & open**. |
| L3 | **Direct loopback URLs typed by hand.** `http://127.0.0.1:<port>/` or `http://localhost:<port>/` typed, pasted from the launcher's status line ("Running at ...") or followed from another program. | The sign-in panel; every API call is 401. `localhost` and `127.0.0.1` are different origins with different `sessionStorage`; only the one the launcher opened has a session. | A bare URL carries nothing; a session needs a sign-in request approved by its connection (only for the page the launcher opened) or by the person. | Press "Ask the app window to sign this page in" and approve the code in the launcher window, or use **Start & open**. The launcher window shows the plain `127.0.0.1` address for this (Copy copies only that address). |
| L4 | **Multiple tabs.** A second tab or window opened by hand. | The second tab shows the sign-in panel while the first keeps working. Reload of the same tab keeps its session. | One session per tab; there is no shared credential. | Press **Start & open** again (each press opens a new tab with its own transaction), or ask the app window from the second tab. At most 16 sessions exist at once; the oldest session is evicted (that tab then shows the sign-in panel). |
| L5 | **The standalone `serve` stderr URL.** Running `redevops-sidecar serve` (or `agentic-os-projects`) without the launcher. | The one-time URL `http://127.0.0.1:<port>/#lc=<code>` is printed once on stderr. Redirecting or discarding stderr hides it. After 300 s or one use it is dead; typing `http://127.0.0.1:8787/` shows the sign-in panel. Standalone mode binds the fixed default port 8787 unless `PROJECTS_PORT=0`. | No launcher holds a secret, so the only credential is the printed code. | Copy the printed URL into a browser within 300 s; if it expired or was used, stop and start `serve` again. Use `PROJECTS_PORT=0` to avoid a fixed, probe-able port. |
| L6 | **Docker and hosted deployments.** `Dockerfile.projects` (`agentic-os-projects` on `0.0.0.0`), `PROJECTS_ALLOWED_HOSTS`, `AGENTIC_OS_LOCAL_CAPABILITY=off`. | With the gate on (default): the one-time URL is in the container log (`docker logs`) and carries the in-container port; a mapping such as `-p 9000:8787` or a host name gives `400 invalid_host` until the exact `Host` value is listed; after 300 s the only way in is to restart the container; traffic is plain HTTP. With `AGENTIC_OS_LOCAL_CAPABILITY=off` there is no gate at all (no session, no Host check): fine only behind the deployment's own authentication, never on a desktop (section 7 item 9); it is refused together with the launcher hand-off. | The gate has no way to learn a public host name or to show a code on a screen the operator cannot see. | Map the same port (`-p 8787:8787`) or set `PROJECTS_ALLOWED_HOSTS` to the exact `Host` values users will type (for example `localhost:9000`); read the URL from `docker logs`. For a real server deployment use `AGENTIC_OS_LOCAL_CAPABILITY=off` only with your own authentication and TLS in front. |
| L7 | **The OAuth callback does not work through the gate.** `GET /api/apps/connect/callback` (hosted OAuth redirect target). | The provider redirects the browser to the callback: the user sees a plain JSON error page (HTTP 403 `fetch_site_not_allowed`, or 401 `auth_required`), not the "Connected" page. The connection is not made. R0-prime ships no configured hosted OAuth app, so nothing in the sample project depends on it. | The redirect is a cross-site navigation: it cannot carry the session header and its `Sec-Fetch-Site` is `cross-site`, which the gate refuses by design. | Not supported on a gated sidecar. Use connectors that take a token or key entered in the app, or deploy a hosted instance with its own authentication (`off`) for OAuth. |
| L8 | **`/docs` and `/redoc` do not render.** | Opening `/docs` or `/redoc` in the address bar gives 401 (no header). Even with a session through a client, the pages load scripts and styles from a CDN, which the CSP (`script-src 'self'`) blocks: a blank page or an unstyled shell with console errors. | The header cannot be added to an address-bar navigation; the CSP forbids third-party script. | Read the schema as JSON from a client that sets `X-Agentic-Session` (`GET /openapi.json`), or generate the documentation offline from the saved JSON. |
| L9 | **The port changes on every Start; a bookmark, restored tab or Back button after Stop/Start shows a connection error with no hint.** (native GUI/lifecycle acceptance finding F2, LOW) | After **Stop** then **Start & open** (or a quit and relaunch) the launcher chose a new ephemeral port, so a restored tab, the Back button or a bookmark of the old address shows the browser's own "connection refused" page. No ReDevOps page explains it (the sign-in panel of L1 appears only when something answers on that port). The old session token is 401 against the new sidecar. | Launcher mode binds an OS-chosen port each start (so a stale sidecar can never collide) and the sessions die with the sidecar. | Do not bookmark or restore; open the app from the launcher again (**Start & open**). Observed by agent `gui` in a controlled headless Chromium (OBSERVED-BROWSER); real Safari/Firefox restore behaviour UNVERIFIED. |
| L10 | **A SIGKILL of the sidecar's bootloader, or of its whole process group, leaks one `_MEI*` extraction directory (about 80 MB) in the user's TMPDIR.** (finding F3, LOW) | Nothing visible. The Python child is still ended by the launcher's stdin tether and no process or listener remains, but the bootloader that would delete the directory did not run. `Stop`, quit and SIGTERM leave nothing. A launcher SIGKILL also leaves an unused redirect file (0600, dead code, swept after 120 s by the next Open). | PyInstaller onefile cleans its extraction directory only from the bootloader process. | It is safe to delete `_MEI*` directories in `$TMPDIR` (`/var/folders/.../T`) when no `redevops-sidecar` process is running (Activity Monitor). The onedir layout in `docs/MACOS_ENTITLEMENTS.md` (exit criterion) removes the cause. |
| L11 | **The Docker buttons ("Enable / Disable / Remove local containers") cannot work from a Finder launch.** (finding F4, LOW) | When docker is not on the launcher's PATH the section is hidden. If it is shown, the buttons fail with "failed to launch: No such file or directory (os error 2)". | The compose directory defaults to `../sidekick-devops`, resolved against the launcher's working directory, which is `/` for a Finder/Dock launch (and a Finder launch's PATH usually hides Docker Desktop in `/usr/local/bin`). | The Docker tier is for terminal-launched development setups only (start the launcher from a terminal in the right directory, or set `RDO_BUNDLE_DIR`). It is not part of the R0-prime end-user path. |
| L12 | **The unsigned `.app` is not a valid signed bundle, and a `ditto` copy inherits quarantine.** (findings F8, F9, INFO) | `codesign --verify --strict` fails ("code has no resources but signature indicates they must be present"); Gatekeeper blocks first launch. Quarantine (`com.apple.quarantine`) is not visible on files inside a mounted quarantined dmg but IS inherited by a `ditto` copy made out of it. | The candidate is deliberately unsigned (decision: do not sign yet). | Sign inner-first (sidecar with the entitlement, launcher, then the bundle; `docs/MACOS_ENTITLEMENTS.md`) before any distribution; do not strip quarantine from an unsigned build in an everyday session. |

Evidence: the gate and shim behaviours (new tab has no session and shows the sign-in panel, reload resumes, 401 on `/docs` and `/openapi.json` without the header, `invalid_host`, single-use and
expiring codes, session cap) are OBSERVED by `tests/test_local_capability.py` (including the shim run in a node VM). The browser-specific parts (session restore, duplicate tab, bookmark
behaviour, how each browser shows the JSON error page) are UNVERIFIED in a real browser. Docker was not run for this document (STATIC from `Dockerfile.projects` and `local_serve.py`).
