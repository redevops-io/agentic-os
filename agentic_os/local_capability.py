"""Local capability gate for the desktop sidecar's loopback HTTP API.

Why this exists: the sidecar listens on 127.0.0.1 and used to answer ANY caller, with
``Access-Control-Allow-Origin: *``. Any web page open in the user's browser could therefore make a
cross-origin anonymous POST to ``/api/sources/confirm`` and have the sidecar walk a local folder.
Loopback is not an access control: every local process and every web page in the user's browser can
reach it. This module makes the API deny-by-default and reachable only with a *capability* that the
launcher (or, standalone, the person who started ``serve``) hands to the browser out-of-band.

Model (full spec: ``docs/LOCAL_API_SECURITY.md``):

* A per-launch **secret** (256 bits, ``secrets``) is generated in memory by the sidecar. It is given to
  the launcher once, over an out-of-band channel, and never travels over HTTP: the launcher proves it
  holds it (and checks the server holds it) with an HMAC challenge, so a stale or foreign process on
  the port cannot be adopted.
* A short-lived, single-use **launch code** is placed by the launcher in the URL *fragment*. The UI
  script exchanges it (POST, JSON) for a **session**: a random session token returned in the response
  body (NOT a cookie: cookies are not port-scoped, so a hostile server on another 127.0.0.1 port would
  receive it). The UI keeps it in ``sessionStorage`` (per tab, per origin including the port) and sends
  it in the ``X-Agentic-Session`` header, plus a **CSRF token** in ``X-Agentic-CSRF`` on every
  state-changing request. The server accepts the header credential only and sets no cookie.
* Defence in depth on every request: strict ``Host`` allowlist (DNS rebinding), ``Origin`` must be
  absent or same-origin, ``Sec-Fetch-Site`` honoured, preflights refused, **no** CORS headers ever,
  security headers and ``Cache-Control: no-store`` on API responses.

Everything is a pure ASGI middleware so it covers every route (including ``/docs``, ``/redoc``,
``/openapi.json``, conditionally mounted routers, and 404s) and is wrapped around the OUTERMOST app.

What this does NOT do: protect against malware running as the same OS user (it can read the
launcher's memory or the browser's storage). See the doc.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Tuple

log = logging.getLogger(__name__)

PROTO = "agentic-os-local-capability/1"
SESSION_HEADER = "x-agentic-session"    # lower-case: ASGI header names are lower-case
CSRF_HEADER = "x-agentic-csrf"
SESSION_PATH = "/api/local/session"
HANDSHAKE_PATH = "/api/local/handshake"
LAUNCH_CODE_PATH = "/api/local/launch-code"
# The sign-in handover (docs/LOCAL_API_SECURITY.md 4.3): the launcher opens a NON-SECRET transaction id; the page proves it is the
# page that asked (a verifier only it holds) and the request is approved either because its connection belongs to this OS account
# or because the person approved it in the app window.
SIGNIN_PATH = "/api/local/signin"                       # launcher (HMAC): open a transaction
SIGNIN_REVOKE_PATH = "/api/local/signin/revoke"         # launcher (HMAC): the browser could not be opened
SIGNIN_LIST_PATH = "/api/local/signin/requests"         # launcher (HMAC): the requests waiting for the person
SIGNIN_DECIDE_PATH = "/api/local/signin/decide"         # launcher (HMAC): the person's Approve / Deny
CLAIM_PATH = "/api/local/claim"                         # page: ask for a sign-in (with the transaction id, if it has one)
CLAIM_REDEEM_PATH = "/api/local/claim/redeem"           # page: collect the session with its verifier
_LAUNCHER_OPS = {SIGNIN_PATH: "agentic-os-signin-v1", SIGNIN_REVOKE_PATH: "agentic-os-signin-revoke-v1",
                 SIGNIN_LIST_PATH: "agentic-os-signin-list-v1", SIGNIN_DECIDE_PATH: "agentic-os-signin-decide-v1"}
LOCAL_PATHS = frozenset({SESSION_PATH, HANDSHAKE_PATH, LAUNCH_CODE_PATH, CLAIM_PATH, CLAIM_REDEEM_PATH, *_LAUNCHER_OPS})
# The short code a page shows and the app window repeats, so the person approves the request of THEIR page (no 0/O, 1/I/L).
_DISPLAY_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
# Paths FastAPI registers itself; never allowed to be public even if a file of that name is vendored.
_RESERVED_PUBLIC = frozenset({"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"})
_SAFE_METHODS = frozenset({"GET", "HEAD"})
_LOOPBACK_NAMES = ("127.0.0.1", "localhost", "[::1]")
_HOST_ANY_PORT = re.compile(r"^(127\.0\.0\.1|localhost|\[::1\])(:\d{1,5})?$")
_B64URL = re.compile(r"^[A-Za-z0-9_-]+$")
_MAX_BODY = 4096
#: ASGI scope key under which the gate hands the application the ``Session`` it has JUST validated for this request. Only the gate
#: writes it (it removes any inbound value first); a header, query parameter or body cannot reach the scope. Server-side code that
#: needs to know "this request passed the capability gate" (the drill-down's session-to-principal bridge) reads it and re-checks it
#: with :meth:`LocalCapability.session_is_live`.
SESSION_SCOPE_KEY = "agentic_os.local_session"
AGENT_SCOPE_KEY = "agentic_os.local_agent"          # set by the gate for a request a connected agent's bearer admitted
AGENT_GATEWAY_PREFIX = "/api/agent-gateway/"
LOCAL_AGENT_TOKEN_PREFIX = "rla_"                      # agentic_os.local_agents.TOKEN_PREFIX
HELLO_PATH = AGENT_GATEWAY_PREFIX + "hello"            # agentic_os.local_agents.HELLO_PATH


def _local_port(scope: Dict[str, Any]) -> Optional[int]:
    """The port of this server that the request arrived on (ASGI ``server``), or None."""
    server = scope.get("server")
    try:
        return int(server[1]) if server and server[1] is not None else None
    except (TypeError, ValueError, IndexError):
        return None


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def handshake_proof(secret: bytes, port: int, client_nonce: str) -> str:
    """HMAC the server returns to prove it holds the launch secret (domain-separated)."""
    msg = f"agentic-os-handshake-v1\n{int(port)}\n{client_nonce}".encode("ascii")
    return b64url(hmac.new(secret, msg, hashlib.sha256).digest())


def mint_proof(secret: bytes, port: int, server_nonce: str) -> str:
    """HMAC the launcher sends to prove it holds the launch secret when asking for a new launch code."""
    msg = f"agentic-os-mint-v1\n{int(port)}\n{server_nonce}".encode("ascii")
    return b64url(hmac.new(secret, msg, hashlib.sha256).digest())


def op_proof(secret: bytes, context: str, port: int, server_nonce: str, *binding: str) -> str:
    """HMAC the launcher sends with a sign-in operation (``_LAUNCHER_OPS``): domain-separated per operation, bound to the port,
    to a single-use server challenge, and to what the operation acts on (a transaction id; a display code and the decision)."""
    msg = "\n".join([context, str(int(port)), server_nonce, *binding]).encode("ascii")
    return b64url(hmac.new(secret, msg, hashlib.sha256).digest())


def verifier_challenge(verifier: str) -> str:
    """The page's commitment to its verifier: base64url(SHA-256(verifier)), as PKCE S256."""
    return b64url(hashlib.sha256(verifier.encode("ascii")).digest())


def _ct_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8", "replace"), b.encode("utf-8", "replace"))


@dataclass
class _Tx:
    expires: Tuple[float, float]
    claims: List[str]                 # ids of the requests that named this transaction, in order
    revoked: bool = False


@dataclass
class _Claim:
    challenge: str                    # verifier_challenge(verifier); the verifier itself never leaves the page until redeem
    code: str                         # the short code the page shows and the app window repeats
    tx: str                           # the transaction it named ("" for a request from a page without one)
    expires: Tuple[float, float]
    state: str                        # "pending" | "approved" | "denied"
    auto: bool = False                # approved because its connection belongs to this OS account (not by the person)
    same_user: Optional[bool] = None  # local_peer.peer_is_same_user for its connection
    contested: bool = False           # another request named the same transaction
    age_from: float = 0.0             # monotonic time it arrived


@dataclass
class Session:
    csrf: str
    expires: Tuple[float, float]      # (monotonic deadline, wall-clock deadline): dead when EITHER passes
    host: str = ""                    # the exact Host the session was established on (lower-case)


class _FailureLimiter:
    """Sliding-window limit on FAILED credential attempts (launch-code exchange, launch-code mint).
    Loopback has a single client address, so this is global, not per-peer: with 256-bit codes it is
    noise-suppression and a guess cap, not the control that makes guessing infeasible."""

    def __init__(self, clock: Callable[[], float], max_failures: int, window: float):
        self._clock, self._max, self._window = clock, max_failures, window
        self._failures: Deque[float] = deque()

    def retry_after(self) -> int:
        now = self._clock()
        while self._failures and now - self._failures[0] >= self._window:
            self._failures.popleft()
        if len(self._failures) >= self._max:
            return max(1, int(self._failures[0] + self._window - now) + 1)
        return 0

    def record_failure(self) -> None:
        self._failures.append(self._clock())


class LocalCapability:
    """In-memory state: the launch secret, outstanding launch codes, handshake challenges, sessions.

    Nothing here is ever persisted. The secret cannot be supplied by the caller: it is generated in
    ``__init__`` and only leaves through :meth:`launcher_handoff` (the out-of-band record)."""

    MAX_CODES = 8
    MAX_SESSIONS = 16
    MAX_CHALLENGES = 16
    MAX_TXS = 8
    MAX_CLAIMS = 8
    MAX_PER_TX = 4
    MAX_DENIED = 32

    def __init__(self, *, port: Optional[int] = None, extra_hosts: Iterable[str] = (),
                 launch_code_ttl: float = 60.0, session_ttl: float = 86400.0,
                 challenge_ttl: float = 30.0, max_failures: int = 10, failure_window: float = 60.0,
                 tx_ttl: float = 60.0, claim_ttl: float = 120.0,
                 clock: Callable[[], float] = time.monotonic,
                 wall_clock: Callable[[], float] = time.time):
        self._secret = secrets.token_bytes(32)           # 256 bits, memory only
        self.port = port
        self.agent_port: Optional[int] = None            # the stable agent port, when this server also listens on one
        self.extra_hosts = frozenset(h.strip().lower() for h in extra_hosts if h and h.strip())
        self.launch_code_ttl = float(launch_code_ttl)
        self.session_ttl = float(session_ttl)
        self.challenge_ttl = float(challenge_ttl)
        self.tx_ttl = float(tx_ttl)
        self.claim_ttl = float(claim_ttl)
        self._txs: Dict[str, _Tx] = {}
        self._claims: Dict[str, _Claim] = {}
        self._denied: Dict[str, Tuple[str, Tuple[float, float]]] = {}   # request id -> (challenge, expiry)
        self._clock = clock
        self._wall = wall_clock
        self._lock = threading.Lock()
        self._codes: List[Tuple[bytes, Tuple[float, float]]] = []
        self._challenges: List[Tuple[bytes, Tuple[float, float]]] = []
        self._sessions: List[Tuple[bytes, Session]] = []
        self._end_listeners: List[Callable[[List[Session]], None]] = []
        # Two independent budgets: noise on the launch-code exchange (any local process can send
        # it) must never lock the launcher out of minting codes.
        self.limiter = _FailureLimiter(clock, max_failures, failure_window)        # POST /api/local/session
        self.mint_limiter = _FailureLimiter(clock, max_failures, failure_window)   # POST /api/local/launch-code

    # ------------------------------------------------------------------ hand-off to the launcher
    def bind_port(self, port: int) -> None:
        self.port = int(port)

    def launcher_handoff(self, host: str, port: int, base_path: str = "",
                         launch_code_ttl: Optional[float] = None,
                         include_launch_code: bool = True) -> Dict[str, Any]:
        """The one-time out-of-band record for the launcher. Contains the secret: never log it.
        ``launch_code`` and ``launch_code_ttl`` are optional on the wire: a launcher that mints its own
        codes (4.4) does not need the first one, and an unused code holds one of the 8 slots for its TTL."""
        import os
        self.bind_port(port)
        rec: Dict[str, Any] = {"v": 1, "proto": PROTO, "event": "ready", "host": host, "port": int(port),
                               "pid": os.getpid(), "base_path": base_path, "secret": b64url(self._secret)}
        if include_launch_code:
            ttl = self.launch_code_ttl if launch_code_ttl is None else float(launch_code_ttl)
            rec["launch_code"] = self.issue_launch_code(ttl)
            rec["launch_code_ttl"] = int(ttl)
        return rec

    # ------------------------------------------------------------------ Host / Origin
    def host_ok(self, host: str) -> bool:
        h = (host or "").strip().lower()
        if not h:
            return False
        if h in self.extra_hosts:
            return True
        if self.port is None:
            return bool(_HOST_ANY_PORT.match(h))
        return any(h == f"{n}:{self.port}" or (self.port == 80 and h == n) for n in _LOOPBACK_NAMES)

    @staticmethod
    def origin_ok(origin: str, host: str) -> bool:
        """Same-origin only: the Origin must be exactly ``http://<the Host header we accepted>``."""
        return origin.strip().lower() == "http://" + host.strip().lower()

    # ------------------------------------------------------------------ launch codes
    # ------------------------------------------------------------------ expiry (two clocks)
    def _deadline(self, ttl: float) -> Tuple[float, float]:
        """time.monotonic does not advance while a laptop sleeps (macOS), the wall clock can be set
        either way. A credential is dead when EITHER clock says so: sleep cannot extend a lifetime
        (the wall clock catches it), a backward wall-clock jump cannot extend one (the monotonic clock
        bounds it), and a forward jump only fails closed (the user opens again from the launcher)."""
        return (self._clock() + ttl, self._wall() + ttl)

    def _alive(self, deadline: Tuple[float, float]) -> bool:
        return self._clock() < deadline[0] and self._wall() < deadline[1]

    def remaining(self, deadline: Tuple[float, float]) -> int:
        return max(0, int(min(deadline[0] - self._clock(), deadline[1] - self._wall())))

    # ------------------------------------------------------------------ launch codes
    def issue_launch_code(self, ttl: Optional[float] = None) -> str:
        code = secrets.token_urlsafe(32)
        expiry = self._deadline(self.launch_code_ttl if ttl is None else float(ttl))
        with self._lock:
            self._purge(self._codes)
            if len(self._codes) >= self.MAX_CODES:
                self._codes.pop(0)
            self._codes.append((_digest(code), expiry))
        return code

    def consume_launch_code(self, code: str) -> bool:
        """Atomically check and burn a code. Compares against every outstanding digest (no early exit)."""
        if not isinstance(code, str) or not _B64URL.match(code) or len(code) > 128:
            return False
        d = _digest(code)
        with self._lock:
            hit = -1
            for i, (stored, _exp) in enumerate(self._codes):
                if hmac.compare_digest(stored, d):
                    hit = i
            if hit < 0:
                return False
            _stored, expiry = self._codes.pop(hit)          # burned whether or not it is still valid
            return self._alive(expiry)

    # ------------------------------------------------------------------ sessions
    def new_session(self, host: str = "") -> Tuple[str, Session]:
        """Create a session bound to the exact ``Host`` it was established on. The token is returned to
        the caller in the response body; it is never a cookie."""
        token = secrets.token_urlsafe(32)
        sess = Session(csrf=secrets.token_urlsafe(32), expires=self._deadline(self.session_ttl),
                       host=(host or "").strip().lower())
        with self._lock:
            ended = self._purge_sessions()
            if len(self._sessions) >= self.MAX_SESSIONS:
                ended.append(self._sessions.pop(0)[1])               # the store pushes the oldest session out: that is an end too
            self._sessions.append((_digest(token), sess))
        self._notify_ended(ended)
        return token, sess

    def find_session(self, tokens: Iterable[str], host: str = "") -> Optional[Session]:
        h = (host or "").strip().lower()
        with self._lock:
            ended = self._purge_sessions()
            found: Optional[Session] = None
            for tok in tokens:
                if not isinstance(tok, str) or len(tok) > 128:
                    continue
                d = _digest(tok)
                for stored, sess in self._sessions:
                    if hmac.compare_digest(stored, d) and sess.host == h:
                        found = sess
        self._notify_ended(ended)
        return found

    def session_is_live(self, sess: object) -> bool:
        """True only for a ``Session`` THIS capability issued that has not expired or been dropped. Identity, not equality: a look-alike
        object (same fields) is not a session."""
        if not isinstance(sess, Session):
            return False
        with self._lock:
            ended = self._purge_sessions()
            live = any(s is sess for _d, s in self._sessions)
        self._notify_ended(ended)
        return live

    def drop_session(self, sess: Session) -> None:
        """End a session (sign-out). Whatever was registered under it (``add_session_end_listener``) is revoked before this returns."""
        with self._lock:
            dropped = [s for _d, s in self._sessions if s is sess]
            self._sessions = [(d, s) for d, s in self._sessions if s is not sess]
        self._notify_ended(dropped)

    def sweep_expired(self) -> int:
        """Drop the sessions whose deadline has passed and tell the listeners, with no request involved. Returns how many ended."""
        with self._lock:
            ended = self._purge_sessions()
        self._notify_ended(ended)
        return len(ended)

    def time_left(self, sess: object) -> float:
        """Seconds until ``sess`` expires by the earlier of the two clocks (0.0 when it is not a session of this capability, or is over)."""
        if not isinstance(sess, Session):
            return 0.0
        return max(0.0, min(sess.expires[0] - self._clock(), sess.expires[1] - self._wall()))

    def add_session_end_listener(self, fn: Callable[[List[Session]], None]) -> None:
        """``fn(sessions)`` is called, synchronously and WITHOUT this object's lock held, for every session that ends by sign-out, expiry or
        being pushed out of the store. It is how something that a session owns (desktop source registrations) is revoked at once instead of
        when the next request looks. A listener that raises is logged (the exception type only) and ignored: it must not keep a sign-out from completing."""
        with self._lock:
            self._end_listeners.append(fn)

    def _notify_ended(self, ended: List[Session]) -> None:
        if not ended:
            return
        with self._lock:
            listeners = list(self._end_listeners)
        for fn in listeners:
            try:
                fn(list(ended))
            except Exception as e:                                  # noqa: BLE001 - a listener's failure never blocks the session's end
                log.warning("a session-end listener failed: %s", type(e).__name__)

    def _purge_sessions(self) -> List[Session]:
        """Remove expired sessions (caller holds the lock) and return them so the caller can notify AFTER releasing it."""
        keep, gone = [], []
        for d, s in self._sessions:                                 # each session is judged once, so none can be dropped without being reported
            (keep if self._alive(s.expires) else gone).append((d, s))
        self._sessions = keep
        return [s for _d, s in gone]

    def _purge(self, store: List[Tuple[bytes, Tuple[float, float]]]) -> None:
        store[:] = [(d, e) for d, e in store if self._alive(e)]

    # ------------------------------------------------------------------ handshake + mint
    def handshake(self, client_nonce: str) -> Optional[Dict[str, Any]]:
        if not (isinstance(client_nonce, str) and _B64URL.match(client_nonce) and 22 <= len(client_nonce) <= 86):
            return None
        server_nonce = b64url(secrets.token_bytes(16))
        with self._lock:
            self._purge(self._challenges)
            if len(self._challenges) >= self.MAX_CHALLENGES:
                self._challenges.pop(0)
            self._challenges.append((_digest(server_nonce), self._deadline(self.challenge_ttl)))
        return {"v": 1, "proto": PROTO, "proof": handshake_proof(self._secret, self.port or 0, client_nonce),
                "server_nonce": server_nonce, "expires_in": int(self.challenge_ttl)}

    def mint_launch_code(self, server_nonce: str, proof: str) -> Optional[str]:
        """Issue a fresh launch code to a caller that proves possession of the secret. The challenge
        is burned on every attempt, right or wrong, so a proof cannot be replayed or ground online."""
        if not (isinstance(server_nonce, str) and _B64URL.match(server_nonce) and len(server_nonce) <= 64):
            return None
        d = _digest(server_nonce)
        with self._lock:
            hit = -1
            for i, (stored, _e) in enumerate(self._challenges):
                if hmac.compare_digest(stored, d):
                    hit = i
            if hit < 0:
                return None
            _stored, expiry = self._challenges.pop(hit)
            if not self._alive(expiry):
                return None
        expected = mint_proof(self._secret, self.port or 0, server_nonce)
        if not isinstance(proof, str) or not _ct_equal(proof, expected):
            return None
        return self.issue_launch_code()

    # ------------------------------------------------------------------ sign-in handover (docs/LOCAL_API_SECURITY.md 4.3)
    def _take_challenge(self, server_nonce: str) -> bool:
        """Burn the single-use challenge ``server_nonce``; True when it was outstanding and alive."""
        if not (isinstance(server_nonce, str) and _B64URL.match(server_nonce) and len(server_nonce) <= 64):
            return False
        d = _digest(server_nonce)
        with self._lock:
            hit = -1
            for i, (stored, _e) in enumerate(self._challenges):
                if hmac.compare_digest(stored, d):
                    hit = i
            if hit < 0:
                return False
            _stored, expiry = self._challenges.pop(hit)
            return self._alive(expiry)

    def launcher_op_ok(self, path: str, server_nonce: str, proof: str, *binding: str) -> bool:
        """The launcher's proof for one sign-in operation: a live single-use challenge (burned on every attempt, right or wrong) and
        the HMAC over it with the operation's context and binding. Nothing else can open, revoke, list or decide sign-ins."""
        if not self._take_challenge(server_nonce):
            return False
        expected = op_proof(self._secret, _LAUNCHER_OPS[path], self.port or 0, server_nonce, *binding)
        return isinstance(proof, str) and _ct_equal(proof, expected)

    def _purge_signin(self) -> None:
        """Caller holds the lock."""
        self._txs = {k: t for k, t in self._txs.items() if self._alive(t.expires)}
        self._claims = {k: c for k, c in self._claims.items() if self._alive(c.expires)}
        self._denied = {k: d for k, d in self._denied.items() if self._alive(d[1])}

    def open_transaction(self) -> Dict[str, Any]:
        """A new sign-in transaction (call only after ``launcher_op_ok``). Its id is NOT a secret: it goes into the URL the browser
        opens, and so into the opener's command line, system logs and the browser's history. Possession of it signs nobody in."""
        tx = secrets.token_urlsafe(16)
        with self._lock:
            self._purge_signin()
            while len(self._txs) >= self.MAX_TXS:
                self._txs.pop(next(iter(self._txs)))
            self._txs[tx] = _Tx(expires=self._deadline(self.tx_ttl), claims=[])
        return {"v": 1, "tx": tx, "expires_in": int(self.tx_ttl)}

    def revoke_transaction(self, tx: str) -> bool:
        """The browser could not be opened (call only after ``launcher_op_ok``): no request can be approved through this
        transaction any more, and every request that already named it and was not collected is denied. After a failed launch a
        request for its transaction is not the person's page: the opener said no browser got the address."""
        with self._lock:
            self._purge_signin()
            t = self._txs.get(tx) if isinstance(tx, str) else None
            if t is None:
                return False
            t.revoked = True
            for cid in t.claims:
                self._deny(cid)
            return True

    def _deny(self, cid: str) -> bool:
        """Caller holds the lock. A denied request leaves the waiting set at once (it no longer takes a slot) and is remembered
        only so that its page learns it was denied."""
        c = self._claims.pop(cid, None)
        if c is None:
            return False
        self._denied[cid] = (c.challenge, c.expires)
        while len(self._denied) > self.MAX_DENIED:
            self._denied.pop(next(iter(self._denied)))
        return True

    def claim(self, tx: str, challenge: str, same_user: Optional[bool]) -> Tuple[Optional[Dict[str, Any]], str]:
        """A page asks to be signed in (``tx``: the transaction its URL carried, or ""). Returns (answer, "") or (None, error code).

        * A request whose connection belongs to ANOTHER OS account (``same_user is False``) is refused outright: this app never
          signs in another account's browser (``another_account``).
        * It is approved at once only when ALL hold: the transaction is live and not revoked, this is the first request that
          named it, and its connection provably belongs to this OS account (``same_user is True``).
        * Anything else waits for the person, who approves it by typing in the app window the code THIS page shows (the window
          never shows codes, so it cannot be steered into approving somebody else's request).
        * A second request for the same transaction takes the first one's automatic approval away (if not yet collected) and both
          wait: one is never silently picked.
        * At most ``MAX_CLAIMS`` requests wait. A request for a live transaction always gets in: past ``MAX_PER_TX`` requests for
          that transaction it pushes out the transaction's own oldest one, and when the whole set is full it pushes out the oldest
          request of other transactions or of none. So a flood can neither keep the page the app just opened out nor stop it
          from contesting a request that raced it (a page pushed out learns that its request is gone and can ask again)."""
        if not (isinstance(challenge, str) and _B64URL.match(challenge) and len(challenge) == 43):
            return None, "bad_request"
        if same_user is False:
            return None, "another_account"
        tx = tx if isinstance(tx, str) and _B64URL.match(tx or "-") and len(tx) <= 64 else ""
        cid = secrets.token_urlsafe(24)
        with self._lock:
            self._purge_signin()
            t = self._txs.get(tx) if tx else None
            live = t is not None and not t.revoked
            if live:
                own = [k for k in t.claims if k in self._claims]
                while len(own) >= self.MAX_PER_TX:
                    self._claims.pop(own.pop(0))
            if len(self._claims) >= self.MAX_CLAIMS:
                if not live:
                    return None, "too_many_requests"
                others = [k for k, c in self._claims.items() if c.tx != tx]
                pending = [k for k in others if self._claims[k].state == "pending"]
                victim = (pending or others or [None])[0]
                if victim is None:
                    return None, "too_many_requests"
                self._claims.pop(victim)
            codes = {c.code for c in self._claims.values()}
            code = ""
            while not code or code in codes:
                raw = "".join(secrets.choice(_DISPLAY_ALPHABET) for _ in range(6))
                code = raw[:3] + "-" + raw[3:]
            c = _Claim(challenge=challenge, code=code, tx=tx if live else "", expires=self._deadline(self.claim_ttl),
                       state="pending", same_user=same_user, age_from=self._clock())
            if t is not None:
                t.claims.append(cid)
            if live:
                if len(t.claims) == 1:
                    if same_user is True:
                        c.state, c.auto = "approved", True
                else:
                    c.contested = True
                    for other in t.claims[:-1]:
                        o = self._claims.get(other)
                        if o is not None:
                            o.contested = True
                            if o.auto and o.state == "approved":
                                o.state, o.auto = "pending", False
            self._claims[cid] = c
            return {"v": 1, "claim": cid, "state": c.state, "code": c.code, "expires_in": int(self.claim_ttl)}, ""

    def redeem(self, claim_id: str, verifier: str) -> Tuple[str, Optional[str]]:
        """The page collects its session: (``"ok"``, claim's host is the caller's job), ``"pending"``, ``"denied"`` or
        ``"invalid"`` (unknown or expired request, or a verifier that does not match: the request is then burned). Atomic: of
        two concurrent redemptions at most one gets ``"ok"``."""
        if not (isinstance(claim_id, str) and _B64URL.match(claim_id or "-") and len(claim_id) <= 64
                and isinstance(verifier, str) and _B64URL.match(verifier or "-") and 43 <= len(verifier) <= 128):
            return "invalid", None
        with self._lock:
            self._purge_signin()
            d = self._denied.pop(claim_id, None)
            if d is not None:
                return ("denied" if _ct_equal(verifier_challenge(verifier), d[0]) else "invalid"), None
            c = self._claims.get(claim_id)
            if c is None:
                return "invalid", None
            if not _ct_equal(verifier_challenge(verifier), c.challenge):
                self._claims.pop(claim_id, None)
                return "invalid", None
            if c.state == "pending":
                return "pending", None
            self._claims.pop(claim_id, None)
            return "ok", None

    def waiting_requests(self) -> Dict[str, Any]:
        """What the app window shows (call only after ``launcher_op_ok``): how many requests wait for the person and whether two
        pages used the same link. No codes and no request ids: the person approves by typing the code their own page shows."""
        with self._lock:
            self._purge_signin()
            pending = [c for c in self._claims.values() if c.state == "pending"]
            return {"waiting": len(pending), "contested": any(c.contested for c in pending)}

    @staticmethod
    def normalise_code(code: Any) -> str:
        """``abc def`` / ``ABC-DEF`` / ``abcdef`` -> ``ABC-DEF``; "" when it is not a display code."""
        if not isinstance(code, str) or len(code) > 32:
            return ""
        raw = "".join(ch for ch in code.upper() if ch not in " -\t")
        if len(raw) != 6 or any(ch not in _DISPLAY_ALPHABET for ch in raw):
            return ""
        return raw[:3] + "-" + raw[3:]

    def decide(self, code: str, approve: bool) -> int:
        """The person's decision (call only after ``launcher_op_ok``): approve or deny the waiting request whose page shows
        ``code`` (already normalised); ``code == "*"`` with ``approve=False`` denies every waiting request. Returns how many
        requests it decided (0 when no waiting request shows that code)."""
        with self._lock:
            self._purge_signin()
            if code == "*":
                if approve:
                    return 0
                ids = [k for k, c in self._claims.items() if c.state == "pending"]
                return sum(1 for k in ids if self._deny(k))
            for k, c in list(self._claims.items()):
                if c.state == "pending" and _ct_equal(c.code, code):
                    if approve:
                        c.state = "approved"
                        return 1
                    return 1 if self._deny(k) else 0
            return 0


# ====================================================================== ASGI middleware
_Headers = List[Tuple[bytes, bytes]]


def _security_headers(no_store: bool) -> _Headers:
    h: _Headers = [
        (b"x-content-type-options", b"nosniff"),
        (b"referrer-policy", b"no-referrer"),
        (b"x-frame-options", b"DENY"),
        (b"cross-origin-opener-policy", b"same-origin"),
        (b"cross-origin-resource-policy", b"same-origin"),
        (b"content-security-policy",
         b"default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
         b"font-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'self'; "
         b"frame-ancestors 'none'; object-src 'none'"),
    ]
    if no_store:
        h += [(b"cache-control", b"no-store"), (b"pragma", b"no-cache")]
    return h


def _is_navigation(hdrs: Dict[str, List[str]]) -> bool:
    """A browser loading a page into a tab (typed address, link, bookmark), as opposed to a page's own request for data."""
    mode = [v.strip().lower() for v in hdrs.get("sec-fetch-mode", [])]
    if mode:
        return mode == ["navigate"]
    accept = ",".join(hdrs.get("accept", [])).lower()
    return "text/html" in accept


def _not_a_page_html(start: str, api: bool) -> bytes:
    """The page shown for an address that is not one of the app's pages. Static words; the only value in it is the start page's path."""
    from html import escape  # noqa: PLC0415
    from .distribution import STORE_NAME, is_mac_app_store
    name = STORE_NAME if is_mac_app_store() else "Agentic Apps"
    if api:
        h1, para = "This address is not a page", (f"It is part of how the pages of {escape(name)} read their data, and it is not meant to be "
                                                   "opened on its own.")
    else:
        h1, para = "There is no page at this address", f"Everything in {escape(name)} is reached from its start page."
    css = ("body{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px;box-sizing:border-box;background:#eef2f3;"
           "color:#0e1a1c;font:16px/1.5 system-ui,-apple-system,'Segoe UI',sans-serif}main{max-width:34rem;background:#fff;"
           "border:1px solid #cbd7d8;border-radius:12px;padding:24px}h1{margin:0 0 12px;font-size:1.5rem}a{color:#0a6d62;"
           "display:inline-block;min-height:24px;padding:6px 0}@media (prefers-color-scheme:dark){body{background:#0a1113;"
           "color:#e8f0f0}main{background:#111b1d;border-color:#2c3d3f}a{color:#5fd6c7}}")
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, '
            f'initial-scale=1"><title>{escape(h1)} · {escape(name)}</title><style>{css}</style></head><body><main><h1>{escape(h1)}</h1>'
            f'<p>{para}</p><p><a href="{escape(start, quote=True)}">Go to the start page of {escape(name)}</a></p></main></body></html>'
            ).encode("utf-8")


def _finish_headers(existing: _Headers, no_store: bool) -> _Headers:
    """Drop every CORS header the app may have set; add ours (ours win for cache-control)."""
    ours = _security_headers(no_store)
    override = {n for n, _ in ours} if no_store else {n for n, _ in ours if n != b"cache-control"}
    kept = [(k, v) for k, v in existing
            if not k.lower().startswith(b"access-control-") and k.lower() not in override]
    return kept + ours


def public_ui_paths(ui_dir: Any, extra: Iterable[str] = ()) -> frozenset:
    """Exact URL paths of the static UI files (plus ``extra``): the only unauthenticated GET surface.
    Dot-files, ``/api/...`` and FastAPI's reserved paths are never public."""
    from pathlib import Path
    paths = set(extra)
    root = Path(ui_dir)
    for f in root.rglob("*"):
        try:
            if not f.is_file():
                continue
            rel = f.relative_to(root).as_posix()
        except (OSError, ValueError):
            continue
        if any(part.startswith(".") for part in rel.split("/")):
            continue
        p = "/" + rel
        if p.startswith("/api/") or p in _RESERVED_PUBLIC:
            continue
        paths.add(p)
    return frozenset(paths)


class LocalCapabilityMiddleware:
    """Wrap the OUTERMOST ASGI app. ``base_path`` is the URL prefix the app is mounted under (or "")."""

    def __init__(self, app: Any, capability: LocalCapability, *, base_path: str = "",
                 public_paths: Iterable[str] = (), body_timeout: float = 10.0):
        self.app = app
        self.body_timeout = float(body_timeout)
        self.cap = capability
        self.base = (base_path or "").rstrip("/")
        self.public = frozenset(p for p in public_paths if p not in _RESERVED_PUBLIC)

    # -------------------------------------------------------------- entry
    async def __call__(self, scope: Dict[str, Any], receive: Callable, send: Callable) -> None:
        kind = scope["type"]
        if kind == "lifespan":
            await self.app(scope, receive, send)
            return
        if kind == "websocket":                      # no websocket route is part of the product
            await send({"type": "websocket.close", "code": 1008})
            return
        if kind != "http":
            return
        if SESSION_SCOPE_KEY in scope or AGENT_SCOPE_KEY in scope:   # never believe a value that arrived with the request: only this gate sets it
            scope = {k: v for k, v in scope.items() if k not in (SESSION_SCOPE_KEY, AGENT_SCOPE_KEY)}
        await self._http(scope, receive, send)

    # -------------------------------------------------------------- helpers
    @staticmethod
    def _agents():
        from .local_agents import LocalAgentStore
        return LocalAgentStore.from_env()

    @staticmethod
    def _headers(scope: Dict[str, Any]) -> Dict[str, List[str]]:
        out: Dict[str, List[str]] = {}
        for k, v in scope.get("headers", []):
            out.setdefault(k.decode("latin-1").lower(), []).append(v.decode("latin-1"))
        return out

    async def _reply(self, send: Callable, status: int, code: str, message: str,
                     extra: Optional[_Headers] = None, body: Optional[Dict[str, Any]] = None) -> None:
        payload = json.dumps(body if body is not None else {"error": {"code": code, "message": message}},
                             separators=(",", ":")).encode("utf-8")
        headers: _Headers = [(b"content-type", b"application/json"),
                             (b"content-length", str(len(payload)).encode("ascii"))]
        headers += extra or []
        await send({"type": "http.response.start", "status": status,
                    "headers": _finish_headers(headers, no_store=True)})
        await send({"type": "http.response.body", "body": payload})

    async def _not_a_page(self, send: Callable, *, api: bool, head: bool = False) -> None:
        payload = _not_a_page_html(self.base + "/", api)
        headers: _Headers = [(b"content-type", b"text/html; charset=utf-8"), (b"content-length", str(len(payload)).encode("ascii"))]
        await send({"type": "http.response.start", "status": 401 if api else 404, "headers": _finish_headers(headers, no_store=True)})
        await send({"type": "http.response.body", "body": b"" if head else payload})

    async def _read_json(self, receive: Callable) -> Optional[Dict[str, Any]]:
        chunks, total = [], 0
        while True:
            try:
                msg = await asyncio.wait_for(receive(), self.body_timeout)
            except asyncio.TimeoutError:
                return None
            if msg["type"] != "http.request":
                return None
            part = msg.get("body", b"")
            total += len(part)
            if total > _MAX_BODY:
                return None
            chunks.append(part)
            if not msg.get("more_body"):
                break
        try:
            data = json.loads(b"".join(chunks).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def _rel(self, path: str) -> Optional[str]:
        if not self.base:
            return path
        if path == self.base:
            return ""
        if path.startswith(self.base + "/"):
            return path[len(self.base):]
        return None

    def _session(self, hdrs: Dict[str, List[str]]) -> Optional[Session]:
        """The session named by the ``X-Agentic-Session`` header (exactly one), established on this very
        Host. Cookies are never consulted: they are not port-scoped."""
        tokens = hdrs.get(SESSION_HEADER, [])
        if len(tokens) != 1:
            return None
        return self.cap.find_session(tokens, hdrs.get("host", [""])[0])

    def _guard_receive(self, receive: Callable) -> Callable:
        """Bound how long a client may leave a request BODY unfinished (a stalled upload would otherwise
        pin the connection, block graceful shutdown and eat file descriptors). After the body is complete
        receive() is passed through untouched (the app may legitimately wait for a disconnect)."""
        state = {"done": False}

        async def guarded() -> Dict[str, Any]:
            if state["done"]:
                return await receive()
            try:
                msg = await asyncio.wait_for(receive(), self.body_timeout)
            except asyncio.TimeoutError:
                state["done"] = True
                return {"type": "http.disconnect"}
            if msg["type"] != "http.request" or not msg.get("more_body"):
                state["done"] = True
            return msg
        return guarded

    # -------------------------------------------------------------- main flow
    async def _http(self, scope: Dict[str, Any], receive: Callable, send: Callable) -> None:
        hdrs = self._headers(scope)
        method = scope["method"].upper()
        rel = self._rel(scope["path"])

        # 0. The stable agent port (Store build): connected agents only, nothing else is served there.
        agent_port = self.cap.agent_port
        if agent_port is not None and _local_port(scope) == agent_port:
            await self._agent_port(scope, receive, send, hdrs, method, rel, agent_port)
            return

        # 1. Host allowlist (DNS rebinding): exactly one Host header, and it must be on the list.
        hosts = hdrs.get("host", [])
        if len(hosts) != 1 or not self.cap.host_ok(hosts[0]):
            await self._reply(send, 400, "invalid_host", "Host header not allowed")
            return
        host = hosts[0].strip()

        # 2. The static UI (and nothing else) is public.
        if method in _SAFE_METHODS and rel is not None and (rel in self.public or rel == ""):
            await self.app(scope, receive, self._wrap_send(send, no_store=False))
            return

        # 3. Everything else is gated. Preflights are refused outright: no CORS is ever offered.
        if method == "OPTIONS" and "access-control-request-method" in hdrs:
            await self._reply(send, 403, "cors_not_supported", "cross-origin requests are not supported")
            return
        origins = hdrs.get("origin", [])
        if origins and (len(origins) != 1 or not self.cap.origin_ok(origins[0], host)):
            await self._reply(send, 403, "origin_not_allowed", "cross-origin requests are not allowed")
            return
        sfs = [v.strip().lower() for v in hdrs.get("sec-fetch-site", [])]
        if sfs and not (len(sfs) == 1 and (sfs[0] == "same-origin" or (sfs[0] == "none" and method in _SAFE_METHODS))):
            await self._reply(send, 403, "fetch_site_not_allowed", "cross-site requests are not allowed")
            return

        if rel in LOCAL_PATHS:
            await self._local(rel, method, hdrs, receive, send, scope)
            return

        # 3b. A connected external agent (agentic_os/local_agents.py): its own bearer admits the Governed Agent Gateway paths and
        # nothing else. It is not a session: it reaches no other /api route, and a request that carries an Origin (a web page) is
        # refused here whatever token it holds. The gateway verifies the same bearer again and applies the agent's grants.
        bearer = hdrs.get("authorization", [])
        tok = bearer[0][7:].strip() if len(bearer) == 1 and bearer[0][:7].lower() == "bearer " else ""
        # Only a token of the local-agent kind takes this path. Any other caller of these routes (the window's own session, with the
        # deployment's static gateway bearer where one is configured) is held to the session rule below, as before.
        if rel is not None and rel.startswith(AGENT_GATEWAY_PREFIX) and tok.startswith(LOCAL_AGENT_TOKEN_PREFIX):
            store = self._agents()
            agent = store.verify(tok) if (store is not None and not origins) else None
            if agent is None:
                await self._reply(send, 401, "agent_auth_required", "a connected agent's token is required")
                return
            await self.app({**scope, AGENT_SCOPE_KEY: agent.id}, self._guard_receive(receive), self._wrap_send(send, no_store=True))
            return

        # 4. Capability: a valid session, plus the CSRF header on anything that can change state.
        sess = self._session(hdrs)
        if sess is None:
            if method in _SAFE_METHODS and _is_navigation(hdrs):
                # A person typed or followed an address that is not a page (the app's pages live at its start page). A browser
                # navigation never carries the session header, so every such address lands here: it gets a short page that says
                # so and links to the start page, not the raw JSON an API caller gets. Nothing about the address is echoed.
                await self._not_a_page(send, api=(rel or "").startswith("/api/"), head=method == "HEAD")
                return
            await self._reply(send, 401, "auth_required", "a local session is required")
            return
        if method not in _SAFE_METHODS:
            presented = hdrs.get(CSRF_HEADER, [])
            if len(presented) != 1 or not _ct_equal(presented[0], sess.csrf):
                await self._reply(send, 403, "csrf_invalid", "missing or invalid CSRF header")
                return
        # The request is authenticated: tell the application WHICH session it was (a new scope; the server's own is untouched).
        await self.app({**scope, SESSION_SCOPE_KEY: sess}, self._guard_receive(receive), self._wrap_send(send, no_store=True))

    async def _agent_port(self, scope: Dict[str, Any], receive: Callable, send: Callable, hdrs: Dict[str, List[str]], method: str,
                          rel: Optional[str], port: int) -> None:
        """The stable agent port. It serves the Governed Agent Gateway to a connected agent's own bearer and nothing else: no UI, no
        session, no launch code, no CORS. A web page is refused whatever it holds (it sends an Origin or Sec-Fetch-Site), and only
        the loopback names of THIS port are accepted as Host (DNS rebinding)."""
        hosts = hdrs.get("host", [])
        if len(hosts) != 1 or hosts[0].strip().lower() not in {f"{n}:{port}" for n in _LOOPBACK_NAMES}:
            await self._reply(send, 400, "invalid_host", "Host header not allowed")
            return
        if hdrs.get("origin") or hdrs.get("sec-fetch-site") or (method == "OPTIONS" and "access-control-request-method" in hdrs):
            await self._reply(send, 403, "web_pages_not_allowed", "this port serves connected agents, not web pages")
            return
        if rel == HELLO_PATH:
            await self._hello(scope, send, hdrs, method)
            return
        if rel is None or not rel.startswith(AGENT_GATEWAY_PREFIX):
            await self._reply(send, 404, "not_found", "this port serves the agent gateway only (/api/agent-gateway/)")
            return
        bearer = hdrs.get("authorization", [])
        tok = bearer[0][7:].strip() if len(bearer) == 1 and bearer[0][:7].lower() == "bearer " else ""
        store = self._agents() if tok.startswith(LOCAL_AGENT_TOKEN_PREFIX) else None
        agent = store.verify(tok) if store is not None else None
        if agent is None:
            await self._reply(send, 401, "agent_auth_required", "a connected agent's token is required",
                              extra=[(b"www-authenticate", b'Bearer realm="rails-agents"')])
            return
        await self.app({**scope, AGENT_SCOPE_KEY: agent.id}, self._guard_receive(receive), self._wrap_send(send, no_store=True))

    async def _hello(self, scope: Dict[str, Any], send: Callable, hdrs: Dict[str, List[str]], method: str) -> None:
        """``GET /api/agent-gateway/hello?kid=<16 hex>&nonce=<16-128 [A-Za-z0-9_-]>``: the proof that this is the app that issued the
        token whose SHA-256 starts with ``kid`` (``LocalAgentStore.hello_proof``), bound to the port the caller connected to. Sends
        no secret: the proof is an HMAC under the token's hash, which the caller already knows. Served on the agent port only, after
        its Host and web-page checks."""
        if method not in _SAFE_METHODS:
            await self._reply(send, 405, "method_not_allowed", "GET only", extra=[(b"allow", b"GET")])
            return
        from urllib.parse import parse_qs
        try:
            q = parse_qs((scope.get("query_string") or b"").decode("latin-1"), max_num_fields=4)
        except ValueError:                                 # more fields than a hello has: refused, not a server error
            await self._reply(send, 400, "bad_request", "a hello carries kid and nonce only")
            return
        kid, nonce = (q.get("kid") or [""])[0], (q.get("nonce") or [""])[0]
        store = self._agents()
        proof = store.hello_proof(kid, nonce, _local_port(scope) or 0) if store is not None else None
        if proof is None:
            await self._reply(send, 404, "unknown_agent", "no connected agent has this key id")
            return
        await self._reply(send, 200, "", "", body={"schema": "rails-agent-hello/1", "proof": proof})

    def _wrap_send(self, send: Callable, *, no_store: bool) -> Callable:
        async def wrapped(message: Dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                message = dict(message)
                message["headers"] = _finish_headers(list(message.get("headers", [])), no_store)
            await send(message)
        return wrapped

    # -------------------------------------------------------------- /api/local/*
    async def _local(self, rel: str, method: str, hdrs: Dict[str, List[str]], receive: Callable,
                     send: Callable, scope: Optional[Dict[str, Any]] = None) -> None:
        cap = self.cap
        if rel == SESSION_PATH and method == "GET":
            sess = self._session(hdrs)
            if sess is None:
                await self._reply(send, 401, "auth_required", "a local session is required")
                return
            await self._reply(send, 200, "", "", body={"v": 1, "csrf_token": sess.csrf,
                                                        "expires_in": cap.remaining(sess.expires)})
            return
        if rel == SESSION_PATH and method == "DELETE":
            sess = self._session(hdrs)
            if sess is None:
                await self._reply(send, 401, "auth_required", "a local session is required")
                return
            presented = hdrs.get(CSRF_HEADER, [])
            if len(presented) != 1 or not _ct_equal(presented[0], sess.csrf):
                await self._reply(send, 403, "csrf_invalid", "missing or invalid CSRF header")
                return
            cap.drop_session(sess)
            await self._reply(send, 200, "", "", body={"ok": True})
            return
        if method != "POST":
            await self._reply(send, 405, "method_not_allowed", "method not allowed",
                              extra=[(b"allow", b"POST" if rel != SESSION_PATH else b"GET, POST, DELETE")])
            return

        # POST endpoints: JSON only (a non-simple content type, so a cross-site form cannot send it).
        ctype = (hdrs.get("content-type", [""])[0] or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            await self._reply(send, 415, "unsupported_media_type", "Content-Type must be application/json")
            return
        data = await self._read_json(receive)
        if data is None:
            limiter = (cap.limiter if rel in (SESSION_PATH, CLAIM_REDEEM_PATH)
                       else cap.mint_limiter if (rel == LAUNCH_CODE_PATH or rel in _LAUNCHER_OPS) else None)
            if limiter is not None:
                limiter.record_failure()
            await self._reply(send, 400, "bad_request", "malformed JSON body")
            return

        if rel == HANDSHAKE_PATH:
            out = cap.handshake(str(data.get("client_nonce", "")))
            if out is None:
                await self._reply(send, 400, "bad_request", "client_nonce must be 22-86 base64url characters")
                return
            await self._reply(send, 200, "", "", body=out)
            return

        if rel == LAUNCH_CODE_PATH:
            # The proof is checked even while the failure budget is spent: it is an HMAC over a
            # single-use server challenge, so a correct one cannot be guessed and a legitimate launcher
            # is never locked out by someone else's bad attempts. Only a FAILED attempt is throttled.
            proof = hdrs.get("x-launcher-proof", [""])[0]
            retry = cap.mint_limiter.retry_after()
            code = cap.mint_launch_code(str(data.get("server_nonce", "")), proof)
            if code is None:
                if retry:
                    await self._reply(send, 429, "rate_limited", "too many failed attempts",
                                      extra=[(b"retry-after", str(retry).encode("ascii"))])
                    return
                cap.mint_limiter.record_failure()
                await self._reply(send, 401, "invalid_proof", "challenge unknown, expired, or proof wrong")
                return
            await self._reply(send, 200, "", "", body={"v": 1, "launch_code": code,
                                                        "expires_in": int(cap.launch_code_ttl)})
            return

        if rel in _LAUNCHER_OPS:
            # The launcher's sign-in operations, authenticated like the mint (and sharing its failure budget): the proof is checked even
            # while the budget is spent, only a FAILED attempt is throttled.
            proof = hdrs.get("x-launcher-proof", [""])[0]
            retry = cap.mint_limiter.retry_after()
            sn = str(data.get("server_nonce", ""))
            tx, decision = data.get("tx", ""), data.get("decision")
            raw_code = data.get("code", "")
            code = "*" if raw_code == "*" else cap.normalise_code(raw_code)
            binding: Tuple[str, ...] = ()
            well_formed = True
            if rel == SIGNIN_REVOKE_PATH:
                well_formed = isinstance(tx, str) and bool(_B64URL.match(tx or "-")) and len(tx) <= 64
                binding = (tx if well_formed else "",)
            elif rel == SIGNIN_DECIDE_PATH:
                well_formed = decision in ("approve", "deny") and bool(code) and not (code == "*" and decision == "approve")
                binding = (code, decision if well_formed else "")
            if not well_formed or not cap.launcher_op_ok(rel, sn, proof, *binding):
                if retry:
                    await self._reply(send, 429, "rate_limited", "too many failed attempts",
                                      extra=[(b"retry-after", str(retry).encode("ascii"))])
                    return
                cap.mint_limiter.record_failure()
                await self._reply(send, 401, "invalid_proof", "challenge unknown, expired, or proof wrong")
                return
            if rel == SIGNIN_PATH:
                out: Dict[str, Any] = cap.open_transaction()
            elif rel == SIGNIN_REVOKE_PATH:
                out = {"v": 1, "revoked": cap.revoke_transaction(tx)}
            elif rel == SIGNIN_LIST_PATH:
                out = {"v": 1, **cap.waiting_requests()}
            else:
                out = {"v": 1, "decided": cap.decide(code, decision == "approve")}
            await self._reply(send, 200, "", "", body=out)
            return

        if rel == CLAIM_PATH:
            tx = data.get("tx", "")
            tx = tx if isinstance(tx, str) else ""
            # Every request's connection is looked up: another account's is refused, only this account's can be approved without
            # the person, and anything that cannot be told waits for the person (agentic_os/local_peer.py). A malformed request is
            # refused first, without the lookup.
            if not (isinstance(data.get("challenge"), str) and _B64URL.match(data["challenge"]) and len(data["challenge"]) == 43):
                await self._reply(send, 400, "bad_request", "the challenge must be 43 base64url characters")
                return
            from .local_peer import peer_is_same_user
            sc = scope or {}
            client, server = sc.get("client"), sc.get("server")
            same_user: Optional[bool] = await asyncio.get_running_loop().run_in_executor(
                None, peer_is_same_user, tuple(client) if client else None, tuple(server) if server else None)
            out, err = cap.claim(tx, data.get("challenge", ""), same_user)
            if out is None:
                status, message = {"bad_request": (400, "the challenge must be 43 base64url characters"),
                                   "another_account": (403, "this page runs under another user account of this computer"),
                                   }.get(err, (429, "too many sign-in requests are waiting"))
                await self._reply(send, status, err, message)
                return
            await self._reply(send, 200, "", "", body=out)
            return

        if rel == CLAIM_REDEEM_PATH:
            retry = cap.limiter.retry_after()
            state, _ = cap.redeem(data.get("claim", ""), data.get("verifier", ""))
            if state == "pending":
                await self._reply(send, 202, "", "", body={"v": 1, "state": "pending"})
                return
            if state != "ok":
                if state == "invalid":
                    if retry:
                        await self._reply(send, 429, "rate_limited", "too many failed attempts",
                                          extra=[(b"retry-after", str(retry).encode("ascii"))])
                        return
                    cap.limiter.record_failure()
                await self._reply(send, 401, "sign_in_" + state, "the sign-in request was " +
                                  {"denied": "denied in the app window", "invalid": "not recognised"}.get(state, "not approved"))
                return
            token, sess = cap.new_session(hdrs.get("host", [""])[0])
            await self._reply(send, 200, "", "",
                              body={"v": 1, "session_token": token, "session_header": "X-Agentic-Session",
                                    "csrf_token": sess.csrf, "csrf_header": "X-Agentic-CSRF",
                                    "expires_in": int(cap.session_ttl)})
            return

        # SESSION_PATH POST: exchange a launch code for a session. The code is checked even while the
        # failure budget is spent: a correct, unexpired, unused 256-bit code cannot be guessed, so serving
        # it costs nothing, and other local processes cannot lock the user out of signing in. Only FAILED
        # attempts are counted and, once the budget is spent, answered 429.
        retry = cap.limiter.retry_after()
        if not cap.consume_launch_code(str(data.get("code", ""))):
            if retry:
                await self._reply(send, 429, "rate_limited", "too many failed attempts",
                                  extra=[(b"retry-after", str(retry).encode("ascii"))])
                return
            cap.limiter.record_failure()
            await self._reply(send, 401, "invalid_launch_code", "launch code invalid, expired, or already used")
            return
        token, sess = cap.new_session(hdrs.get("host", [""])[0])
        await self._reply(send, 200, "", "",
                          body={"v": 1, "session_token": token, "session_header": "X-Agentic-Session",
                                "csrf_token": sess.csrf, "csrf_header": "X-Agentic-CSRF",
                                "expires_in": int(cap.session_ttl)})


def install(app: Any, capability: LocalCapability, *, base_path: str = "",
            public_paths: Iterable[str] = ()) -> None:
    """Wrap ``app`` (a Starlette/FastAPI instance: the OUTERMOST one) with the capability gate."""
    app.add_middleware(LocalCapabilityMiddleware, capability=capability, base_path=base_path,
                       public_paths=tuple(public_paths))
