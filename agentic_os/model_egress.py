"""Who may receive what a person wrote or registered: explicit, per endpoint, per category, revocable. Nothing is implied by configuration.

A model endpoint that is merely CONFIGURED (``SIDEKICK_MODEL_BASE_URL``, a settings file) receives nothing from the installed app. To send anything, the
person authorizes THAT endpoint for named categories of their own content:

    question    the words they typed to Sidekick
    context     entries from "Your context" (their terms, notes, objectives and preferences)
    knowledge   passages from documents they registered
    app_state   records and figures from their applications

The decision (``decide``) is the governed router's (``agentic_os.governance.routing``): fail-closed, no public fallback, in-boundary endpoints first, an
endpoint's classification ceiling (here: the most sensitive category it was authorized for) enforced. Whether an endpoint is INSIDE the person's trust
boundary is CHECKED (``llm._is_in_boundary_host``), never taken from what was typed; an endpoint outside it needs a separate, explicit ``allow_external``.
One attempt, one endpoint: a failure never falls through to another provider. A key is either named by an environment variable NAME and read at the
moment of use, or entered once and kept in the app's encrypted credential store (``agentic_os/desktop_credentials.py``, in a desktop build whose launcher hands over its key) under
``model/<endpoint id>``, read at the moment of use too. No key, URL credential or secret is ever stored in
this module's files or shown back: an endpoint says only whether a key is kept. An endpoint with a kept key needs ``https://`` unless its host is on this
computer or its private network (:func:`plain_http_allowed`, the launcher's rule). The audit records the endpoint, the categories, counts, sizes and a
digest of what was sent, never the content.

Any OpenAI-compatible server is an endpoint: a base address, a model and (optionally) a key. Three helpers serve the screens that set one up:
:func:`detect_local` looks for a model server on this computer (loopback only, no key, the common ports of :data:`LOCAL_SERVERS`; a server counts as
found only when ``/v1/models`` answers with a list of models, never because a port is open), :func:`list_models` lists the models an address serves
(``GET /v1/models``, with a key that is used for that one request and not kept), and :meth:`ModelEgress.test` makes one minimal real request to an
authorized endpoint and says in plain words whether it answered.

Roles (optional): an endpoint may name who uses it, ``sidekick`` (answers questions), ``apps`` (the person's governed apps and the suite services
they start) and ``planner`` (mission planning). Roles RESTRICT: an endpoint that names roles is used only for those roles, never for another one.
An endpoint that names none (one authorized before roles existed) serves every role, except where a role must be named explicitly: an endpoint's key is
copied into the suite's generated environment only for an endpoint that names ``apps`` (``for_role(..., named_only=True)``).

The boundary is checked again whenever the authorizations are read: an endpoint saved as inside whose address no longer counts as inside (the rule
became stricter, TF-11) is not used until the person authorizes it again (``needs_consent`` in its public form).
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

from agentic_os._platform import files, locks
from agentic_os.governance.classification import DataClassification as DC
from agentic_os.governance.policy import PrivacyMode
from agentic_os.governance.routing import ExecutionBoundary, GovernedModelRouter, ModelEndpoint, ModelRequest, RoutingRefused, TaskClass
from agentic_os.user_context.model import ContextError

SCHEMA = "aos.model-egress/v1"
FILE = "model-egress.json"
AUDIT = "model-egress-audit.jsonl"
CATEGORIES = ("question", "context", "knowledge", "app_state")
CLASSIFICATION = {"question": DC.INTERNAL, "context": DC.CUSTOMER_CONFIDENTIAL, "knowledge": DC.CUSTOMER_CONFIDENTIAL, "app_state": DC.CUSTOMER_CONFIDENTIAL}
CATEGORY_WORDS = {"question": "the words you type to Sidekick", "context": "entries from Your context", "knowledge": "passages from documents you registered",
                  "app_state": "records and figures from your applications"}
MAX_ENDPOINTS = 10
_KEY_ENV = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
ENV_ENDPOINTS = ("SIDEKICK_MODEL_BASE_URL", "REDEVOPS_LLM_BASE_URL")
#: For each address variable: the variable that names its model, and the variables that may hold its key, in the order its readers take them
#: (agentic_os/sidekick_assistant.py, agentic_os/llm_env.py). Only names: a value is read where it is used, never shown.
ENV_FAMILY = {"SIDEKICK_MODEL_BASE_URL": ("SIDEKICK_MODEL_NAME", ("SIDEKICK_MODEL_API_KEY",)),
              "REDEVOPS_LLM_BASE_URL": ("REDEVOPS_LLM_MODEL", ("REDEVOPS_LLM_API_KEY", "OPENAI_API_KEY"))}
_NO_KEY = ("", "EMPTY", "none", "None", "-")          # what some deployments put in a key variable for a keyless server (agentic_os/llm_env.py)
#: The longest key accepted (real API keys are far shorter).
MAX_KEY = 4096
#: Where a model server on this computer listens by default: (name, base address). Loopback only. Several servers share a port (8080: llama.cpp's
#: server, LocalAI; 8000: vLLM, mlx-lm, SGLang; 5000: text-generation-webui, KoboldCpp), so the name says which kinds answer there.
LOCAL_SERVERS = (("Ollama", "http://127.0.0.1:11434"), ("LM Studio", "http://127.0.0.1:1234"), ("llama.cpp or LocalAI", "http://127.0.0.1:8080"),
                 ("vLLM, mlx or SGLang", "http://127.0.0.1:8000"), ("Jan", "http://127.0.0.1:1337"), ("text-generation-webui or KoboldCpp", "http://127.0.0.1:5000"))
#: Who may use an endpoint, and the categories that use needs.
ROLES = ("sidekick", "apps", "planner")
ROLE_CATEGORIES = {"sidekick": ("question",), "apps": ("app_state",), "planner": ("question",)}
ROLE_WORDS = {"sidekick": "Sidekick", "apps": "your apps and the suite services", "planner": "mission planning"}
#: Where else to look, for a server on another port: ``Name=http://127.0.0.1:8080;Other=http://[::1]:9000``. Replaces the
#: defaults when set; anything that is not a loopback address is ignored.
LOCAL_SERVERS_ENV = "AGENTIC_OS_LOCAL_MODEL_SERVERS"
_LOCAL_WAIT = 1.5
_READ_CAP = 256 * 1024
_MAX_MODELS = 50
_MODEL_ID = re.compile(r"^[\x21-\x7e][\x20-\x7e]{0,199}$")


#: How long a held write of a new key or settings file waits before it is tried again (seconds): an antivirus scan of a new file, slow when the
#: scan's cloud lookup cannot be reached, is the usual holder (Windows audit W-2). About 4 s of waits per file (each try may also spend about
#: 1 s in files.replace_file's own retries). An Authorize writes two files under the settings lock, so in the worst case another writer's
#: 10 s wait for that lock runs out first: it is then told store_busy (409), never a bare error.
WRITE_WAITS_S = (0.25, 0.5, 1.0, 2.0)


def credential_name(auth_id: str) -> str:
    """Where an endpoint's kept key lives in the credential store."""
    return "model/" + auth_id


def plain_http_allowed(host: str) -> bool:
    """Plain ``http://`` only to this computer or its private network: loopback, RFC 1918, link-local, ``fc00::/7``, the IPv4-mapped forms of these, and
    ``localhost`` / ``*.local`` names. The same rule as the launcher's (``deploy/launcher/src-tauri/src/linked_apps.rs`` ``plain_http_allowed``)."""
    h = (host or "").strip().strip("[]").lower()
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        name = h[:-1] if h.endswith(".") else h
        return name == "localhost" or (len(name) > len(".local") and name.endswith(".local"))

    def v4(a: ipaddress.IPv4Address) -> bool:
        return a.is_loopback or a.is_link_local or any(a in ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
    if isinstance(ip, ipaddress.IPv4Address):
        return v4(ip)
    if ip.ipv4_mapped is not None:
        return v4(ip.ipv4_mapped)
    return ip.is_loopback or ip in ipaddress.ip_network("fe80::/10") or ip in ipaddress.ip_network("fc00::/7")


#: The rule for a key (the launcher's too): it travels only over https://, unless the address is on this computer or its private network. Said
#: wherever a key is refused for that reason: when it is typed, when a saved one would be kept for such an address, and when one would be sent.
HTTPS_RULE = "A key is sent only over https:// to an address outside this computer and its private network."
HTTPS_REQUIRED = HTTPS_RULE + " Use the https:// address of that server."
#: The box of Settings › Models (redevops-projects ContextPlaces.tsx) that removes the key saved for an address when it is authorized again: the
#: way to keep a plain-http outside address without its key (B8-01 N-A1/N-A2). Settings shows it only while the credential store is open.
REMOVE_KEY_BOX = "Remove the key saved for this address and model"


def key_may_travel(url: str) -> bool:
    """Whether a key may be sent to ``url``: over https://, or over plain http:// only to this computer or its private network
    (:func:`plain_http_allowed`)."""
    p = urlparse(str(url or ""))
    return p.scheme == "https" or (p.scheme == "http" and plain_http_allowed(p.hostname or ""))


_log = logging.getLogger(__name__)


def _default_credentials():
    from agentic_os.desktop_credentials import CREDENTIALS
    return CREDENTIALS


NEEDS_CONSENT = ("This address no longer counts as inside your network (the rule for which addresses are inside became stricter). Nothing is sent "
                 "to it until you authorize it again, as an outside address if it is one.")

#: Whether an endpoint's key can be used now (:meth:`ModelEgress.key_state`). ``none_needed``: no key is kept or named for it (a local or keyless
#: server). ``readable``: a kept key the open store holds, or a named variable that is set. ``inaccessible``: a kept key while the credential store
#: is closed (locked, cancelled, denied, timed out, a different key: one state; the item is not probed). ``missing``: a kept key the open store does
#: not hold (absent, empty or unreadable), or a named variable that is not set. Inaccessible is never reported as missing, nor the reverse.
KEY_STATES = ("none_needed", "readable", "inaccessible", "missing")
_KEY_PROBLEM = {"inaccessible": "key_inaccessible", "missing": "key_missing"}
#: What is said of a selected endpoint that cannot answer now, after "…, but it cannot answer now: " (no key, no secret, never a probe result).
_STORE_CLOSED = "the app's credential store is not open"
#: What is said of a saved key while the store is closed (B8-01 N-D2). True whether the store is locked, its prompt was cancelled, or the app's
#: item in the computer's secret store is missing or replaced (the sidecar cannot tell these apart): the key is not removed, and it is used
#: once the store opens again; never "nothing needs to be entered again", which is false while that item is gone.
KEY_NOT_REMOVED = "It is not removed: once the app's credential store opens again, it is used without being entered again."
#: What a missing kept key says, wherever it is said (model_status, Test, Sidekick): never the closed store's "cannot be read" (B8-01 N3).
KEY_MISSING_REMEDY = "Enter the key again in Settings › Models."
#: Why a selected endpoint whose key may not travel to it cannot answer (problem ``https_required``), after "…, but it cannot answer now: ".
_HTTPS_CANNOT_ANSWER = "a key is sent only over https:// to an address outside this computer and its private network"
#: What a model that needs confirming again lets the person do (B8-01 N-C1), unless its key could not be kept there (W-N1, consent_remedy).
CONFIRM_AGAIN = "Confirm it again in Settings › Models."
#: How an address whose key is read from a variable is kept without it (B8-01 N-L8): authorizing it again keeps the variable, and Settings ›
#: Models shows its remove box for a saved key only, so it is revoked first.
_REVOKE_STEP = "revoke this address in Settings › Models, then authorize it again with no key"
#: Where a server that asks for a key can be given one, when its address is plain http:// outside this computer's network (B8-01 N-A3).
KEY_ONLY_OVER_HTTPS = ("Its key can be sent only to its https:// address: " + _HTTPS_CANNOT_ANSWER + ".")


def reading_remedy(remedy: str) -> str:
    """The store's remedy (:func:`agentic_os.desktop_credentials.unavailable_remedy`) where it follows words about reading the SAVED key: it opens
    the store for reading that key as much as for keeping a new one (B8-01 C1)."""
    lead = "To keep a key:"
    return "To read the saved key:" + remedy[len(lead):] if isinstance(remedy, str) and remedy.startswith(lead) else remedy


@dataclass(frozen=True)
class Authorization:
    id: str
    url: str
    model: str
    boundary: str                       # "inside" | "outside": CHECKED when authorized
    categories: Tuple[str, ...]
    key_env: str = ""
    note: str = ""
    authorized_at: float = 0.0
    authorized_by: str = ""
    key_stored: bool = False            # a key is kept for it in the credential store (never the key itself)
    roles: Tuple[str, ...] = ()         # who uses it (ROLES); empty = not said
    needs_consent: bool = False         # saved as inside, but its address no longer counts as inside: not used until authorized again

    def public(self) -> Dict[str, Any]:
        out = {"id": self.id, "url": self.url, "model": self.model, "boundary": self.boundary, "categories": list(self.categories), "key_env": self.key_env,
               "note": self.note, "authorized_at": self.authorized_at, "authorized_by": self.authorized_by, "key_stored": self.key_stored,
               "roles": list(self.roles)}
        if self.needs_consent:
            out["needs_consent"] = True
        return out

    def serves(self, role: str, *, named_only: bool = False) -> bool:
        """Whether this endpoint may be used for ``role``: it names the role, or (unless ``named_only``) it names no role at all."""
        return role in self.roles or (not self.roles and not named_only)


@dataclass
class Decision:
    permitted: bool
    reason: str
    authorization: Optional[Authorization] = None
    categories: Tuple[str, ...] = ()


def _boundary_check(url: str) -> bool:
    from agentic_os.app.llm import _is_in_boundary_host
    return _is_in_boundary_host(url)


def normalize_base(url: str) -> str:
    """The base address the app talks to: no trailing slash, and without a trailing ``/v1`` or ``/v1/chat/completions`` (the client adds its own path, so
    ``http://host:8000/v1`` would otherwise become ``/v1/v1/chat/completions`` and fail without a word)."""
    u = (url or "").strip().rstrip("/")
    for tail in ("/chat/completions", "/v1"):
        if u.endswith(tail):
            u = u[: -len(tail)].rstrip("/")
    return u


#: What the suite's environment file (model.env) carries safely, as compose reads it: printable ASCII without a space, a quote mark (') or a
#: backslash (a trailing one turns the closing quote into an escaped quote, and compose then prints the whole value, key included). A key,
#: a model name and an address are checked against it when they are authorized (reviews R5-1, R6-2, R6-3).
ENV_SAFE_TEXT = re.compile(r"^[\x21-\x26\x28-\x5b\x5d-\x7e]*$")


def _clean_url(raw: Any) -> str:
    u = str(raw or "").strip()
    if not ENV_SAFE_TEXT.match(u):
        # urlparse drops tabs and line breaks before parsing, so they would otherwise be stored with the address (review R6-3)
        raise ContextError("bad_url", "The address has a space, a line break, a quote mark (') or a backslash, or a character that is not plain "
                                      "text. Give the endpoint's base address, like http://127.0.0.1:8000.")
    p = urlparse(u)
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password or p.query or p.fragment or len(u) > 300 or "\x00" in u:
        raise ContextError("bad_url", "Give the endpoint's base address, like http://127.0.0.1:8000 (no password, query or fragment in it).")
    return normalize_base(u)


class ModelEgress:
    def __init__(self, directory: "str | os.PathLike[str]", *, clock: Callable[[], float] = time.time, in_boundary: Callable[[str], bool] = _boundary_check,
                 environ: Optional[Dict[str, str]] = None, credentials: Any = None):
        self.dir = Path(os.fspath(directory))
        self.path = self.dir / FILE
        self.audit_path = self.dir / AUDIT
        self._lock = self.dir / (FILE + ".lock")
        self._clock, self._in_boundary = clock, in_boundary
        self._environ = environ
        self._credentials = credentials
        #: whether the screen this answers can name an environment variable (the web Models page); the launcher's Model view cannot
        self.env_field = True

    @property
    def credentials(self):
        """The credential store kept keys live in (the process's one store unless one was injected)."""
        return self._credentials if self._credentials is not None else _default_credentials()

    def credentials_state(self) -> Dict[str, Any]:
        """What a screen may say: whether a key can be kept here (``available``), which secret store of the operating system holds the key that
        unlocks kept keys (``store``) and that in words (``words``). Never a name or a value."""
        creds = self.credentials
        available = bool(getattr(creds, "available", False))
        state = getattr(creds, "state", None)
        out: Dict[str, Any] = {"available": available}
        try:
            said = state() if callable(state) else {}
        except Exception:                                           # noqa: BLE001 - a screen still learns whether a key can be kept
            said = {}
        if isinstance(said, dict):
            out["store"] = str(said.get("store") or "") if available else ""
            if isinstance(said.get("words"), str):
                out["words"] = said["words"]
            if said.get("problem") == "key_mismatch" and not available:
                out["problem"] = "key_mismatch"                     # the screens say why no key can be kept, and the save refuses with it
        if not available:
            # what the person can do about it (a desktop build: a new start with the computer's secret store answering), and whether a key
            # named by an environment variable can reach this app at all, so that a screen offers only the way that works (DMG audit MJ-5)
            if self._packaged() and out.get("problem") != "key_mismatch":
                from agentic_os.desktop_credentials import unavailable_remedy
                remedy = unavailable_remedy()
                if remedy:
                    out["remedy"] = remedy
            out["env_keys"] = self.env_keys_reach()
            out["env_words"] = self._env_words()
        return out

    # ── a key named by an environment variable: where it can reach this app ──────────────────────────────────────
    def _env(self) -> Dict[str, str]:
        return os.environ if self._environ is None else self._environ          # type: ignore[return-value]

    def _packaged(self) -> bool:
        """An installed desktop app: a launcher hands this process the store's key (DesktopCredentials.expect_launcher) and starts it with an
        allowlisted environment (deploy/launcher/src-tauri/src/sidecar_env.rs). Not a server image, which is a packaged build too."""
        return bool(getattr(self.credentials, "launcher", False))

    def env_keys_reach(self) -> bool:
        """Whether naming an environment variable is a way a key can reach this app. Not in an installed macOS build: an app opened from Finder,
        the Dock or the Mac App Store gets launchd's environment, not a shell's, so no variable a person sets reaches it. Elsewhere it can:
        a server or a command started from a shell, an AppImage, deb or snap started from a shell, Windows user variables; the launcher
        passes on only the names the runtime reads and those listed in AGENTIC_OS_SIDECAR_ENV."""
        return not (self._packaged() and sys.platform == "darwin")

    def _env_words(self) -> str:
        if not self._packaged():
            return "The variable must be set in the environment this service is started with."
        if sys.platform == "darwin":
            return "An app opened from Finder, the Dock or the App Store does not receive variables set in a shell, so a key cannot be named that way here."
        return ("The variable must be set where the app is started, and its name listed in AGENTIC_OS_SIDECAR_ENV there too (a name the app reads "
                "itself, such as OPENAI_API_KEY, needs no listing); then quit the app and open it again.")

    def key_help(self, key_env: str = "", url: str = "") -> str:
        """Where the key of a server that asks for one can be given in this app now (it follows "The server asks for a key"): the API key field
        when the credential store is open; else a named variable, when one can reach this app; else what to do to open the store. For an
        address ``url`` a key may not travel to (plain http:// outside this computer's network), only its https:// address (B8-01 N-A3): a key
        typed there would be refused."""
        cs = self.credentials_state()
        name = str(key_env or "")
        if name and _KEY_ENV.match(name) and not (self._env().get(name) or "").strip():
            # the key is to come from a variable: say that it is not set, never only "the API key field" (B8-01 W-3)
            return "No key was sent: " + self.env_key_missing(name, then="then try again")
        if url and not key_may_travel(url):
            return KEY_ONLY_OVER_HTTPS + " Use the https:// address of that server, then try again."
        if cs["available"]:
            return "Enter its key in the API key field, then try again."
        if cs["env_keys"] and self.env_field:
            return f"Name the environment variable that holds its key (the name, not the key). {cs['env_words']}"
        return ("This app cannot keep a key right now, so a server that needs one cannot be used yet. "
                + (cs.get("remedy") or cs.get("words") or "")).strip()

    # ── the person's authorizations ───────────────────────────────────────────────────────────────────────
    def _read(self) -> Tuple[List[Authorization], str]:
        if not self.path.exists():
            return [], "empty"
        try:
            doc = json.loads(files.read_regular(self.path).decode("utf-8"))
            if doc.get("schema") != SCHEMA:
                raise ValueError
            out = []
            for d in doc.get("endpoints", []):
                cats = tuple(c for c in d.get("categories", []) if c in CATEGORIES)
                if cats and d.get("boundary") in ("inside", "outside"):
                    roles = tuple(r for r in ROLES if r in set(d.get("roles") or ()))
                    # the boundary is checked again on every read (never trusted from the file): a saved "inside" whose address is outside under
                    # today's rule (TF-11) stays listed, so that the person can see and revoke it, but it is not used until they authorize it again
                    stale = d["boundary"] == "inside" and not self._in_boundary(str(d["url"]))
                    out.append(Authorization(str(d["id"]), str(d["url"]), str(d.get("model", "")), d["boundary"], cats, str(d.get("key_env", "")),
                                             str(d.get("note", ""))[:200], float(d.get("authorized_at", 0)), str(d.get("authorized_by", "")),
                                             d.get("key_stored") is True, roles, stale))
            return out, "ok"
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return [], "corrupt"                                                # an unreadable file authorizes nothing

    def list(self) -> List[Authorization]:
        return self._read()[0]

    def state(self) -> str:
        return self._read()[1]

    def _write(self, rows: List[Authorization]) -> None:
        files.atomic_write(self.path, json.dumps({"schema": SCHEMA, "endpoints": [{k: v for k, v in r.public().items() if k != "needs_consent"} for r in rows]},
                                                 indent=1, sort_keys=True).encode("utf-8"))

    def authorize(self, url: Any, *, categories: Iterable[str], model: str = "", allow_external: bool = False, key_env: str = "", note: str = "",
                  actor: str = "person", key: Any = None, keep_key: bool = False, roles: Iterable[str] = (), forget_key: bool = False) -> Authorization:
        """Authorize ``url`` for ``categories``. ``key``: a key to keep in the credential store for this endpoint (never stored in this module's
        files, never echoed). Re-authorizing the same address and model KEEPS the key already kept for it unless a new ``key`` or a ``key_env``
        replaces it, or ``forget_key`` removes it (B8-01/S8): the new row takes over the old row's id, so its credential reference still names
        the kept item, whether or not the store is open now, and the key is never read for it. ``keep_key`` is accepted and means the same. A
        key read from a variable is kept the same way: the new row names the old row's ``key_env`` (B8-01 N-L8: Confirm again sends nothing
        about the key, and a screen with a key field has no variable field).
        ``roles``: who uses it (:data:`ROLES`); each role needs its categories (:data:`ROLE_CATEGORIES`)."""
        u = _clean_url(url)
        model = str(model or "").strip()
        cats = tuple(c for c in CATEGORIES if c in set(categories or ()))
        if not cats or set(categories or ()) - set(CATEGORIES):
            raise ContextError("bad_categories", f"Choose what this endpoint may receive: {', '.join(CATEGORIES)}.")
        if isinstance(roles, str) or not all(isinstance(r, str) for r in (roles or ())) or set(roles or ()) - set(ROLES):
            raise ContextError("bad_roles", f"A role is one of: {', '.join(ROLES)}.")
        role_list = tuple(r for r in ROLES if r in set(roles or ()))
        if not ENV_SAFE_TEXT.match(model) or len(model) > 200:
            # the suite's environment file (model.env) carries only these characters: refused here, not when it is written (reviews R5-1, R6-2)
            raise ContextError("bad_model", "The model name has a space, a quote mark ('), a backslash or a character that is not plain text, "
                                            "which the suite's environment file cannot hold, or is too long.")
        for r in role_list:
            missing = [c for c in ROLE_CATEGORIES[r] if c not in cats]
            if missing:
                raise ContextError("bad_roles", f"To be used by {ROLE_WORDS[r]}, this endpoint must also be allowed to receive "
                                                + ", ".join(CATEGORY_WORDS[c] for c in missing) + ".")
        if key_env and not _KEY_ENV.match(str(key_env)):
            raise ContextError("bad_key_env", "Name the environment variable that holds the key (upper-case letters, digits and underscores), not the key itself.")
        if key_env and not key_may_travel(u):
            # a key named by a variable follows the same https rule as a typed or a kept one (B8-01 N-A4): such a row would send nothing
            raise ContextError("https_required", HTTPS_REQUIRED)
        if key_env and self._packaged() and not self._env().get(str(key_env)):
            # an installed app's environment was fixed when it started: a variable that is not set now never will be in this run, so an
            # endpoint saved with it would send no key (DMG audit MJ-5). A server or command keeps the old behaviour (set it, start again).
            raise ContextError("key_env_unset", f"The variable {key_env} is not set for this app, so no key can be read from it. {self._env_words()}")
        if key is not None and not isinstance(key, str):
            raise ContextError("bad_key", "The key must be text.")
        key = (key or "").strip()
        if key:
            if key_env:
                raise ContextError("bad_key", "Give either the key or the name of the variable that holds it, not both.")
            if len(key) > MAX_KEY or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7f for ch in key):
                raise ContextError("bad_key", "That does not look like a key: it has spaces, line breaks or control characters, or is too long.")
            if not ENV_SAFE_TEXT.match(key):
                # never echoed: the words name the kind of character only (review R6-2)
                raise ContextError("bad_key", "That key has a quote mark ('), a backslash or a character that is not plain text, which the "
                                              "suite's environment file (model.env) cannot hold; keys never contain one. Check what was pasted.")
            cs = self.credentials_state()
            if not cs["available"]:
                from agentic_os.desktop_credentials import KEY_MISMATCH, UNAVAILABLE
                # a store kept closed because the key differs from the one the saved keys were locked with says so, never "not open"
                raise ContextError("credentials_unavailable", (cs.get("words") or KEY_MISMATCH) if cs.get("problem") == "key_mismatch" else UNAVAILABLE)
            p = urlparse(u)
            if p.scheme != "https" and not plain_http_allowed(p.hostname or ""):
                raise ContextError("https_required", HTTPS_REQUIRED)
        inside = bool(self._in_boundary(u))
        if not inside and not allow_external:
            raise ContextError("external_not_allowed", "That address is outside your trust boundary: what you authorize would leave this computer's network. "
                                                      "Confirm that you want this explicitly.")
        files.ensure_private_dir(self.dir)
        try:
            a, replaced = self._authorize_locked(u, model, cats, inside, key, key_env, forget_key is True, note, actor, role_list)
        except locks.LockTimeout:
            raise ContextError("store_busy", "Another change to the model settings is still running, so nothing was changed. Try again in a "
                                             "moment.") from None
        self.audit("authorize", endpoint=a.id, boundary=a.boundary, categories=",".join(cats), actor=actor, key_stored=a.key_stored, roles=",".join(role_list))
        self._notify()
        return a

    def _authorize_locked(self, u: str, model: str, cats: tuple, inside: bool, key: str, key_env: str, forget_key: bool, note: Any, actor: str,
                          role_list: tuple) -> Tuple["Authorization", list]:
        with locks.file_lock(str(self._lock), timeout=10.0):
            rows, st = self._read()
            if st == "corrupt":
                raise ContextError("store_unavailable", "The endpoint settings file cannot be read; nothing was changed.")
            replaced = [r for r in rows if r.url == u and r.model == model]
            rows = [r for r in rows if not (r.url == u and r.model == model)]
            if len(rows) >= MAX_ENDPOINTS:
                raise ContextError("too_many", f"At most {MAX_ENDPOINTS} endpoints.")
            # the saved key is KEPT unless it is explicitly replaced (a new key, a named variable) or removed (forget_key): the new row takes over
            # the old row's id, so its credential reference still names the kept item. The key is not read for it, so this works with the store
            # open or closed (B8-01/S8: Confirm again, a configuration change and a retry never drop a saved key)
            # a key read from a variable is a credential reference too (B8-01 N-L8): kept the same way, with the row's id, unless replaced or removed
            kept, kept_env = self._kept_reference(replaced, key, key_env, forget_key)
            if kept is not None and not self._key_file_there(kept):
                kept = None                     # its key file is gone (B8-01 N-FD1): nothing is kept, so the new row is never said to keep a key
            if (kept is not None or kept_env is not None) and not key_may_travel(u):
                # a kept key (or key variable) follows the same https rule as a typed one, whether the store is open or closed (B8-01 F5,
                # N-L8): never kept for an address it could only be sent to over plain http outside this computer's network. Nothing is
                # changed or deleted. The words name the way to keep the address without its key (N-A2)
                raise ContextError("https_required", self.kept_key_refused(a=kept or kept_env))
            if kept_env is not None:
                key_env = kept_env.key_env
            reuse = kept or kept_env
            a = Authorization(reuse.id if reuse is not None else "me_" + secrets.token_hex(5), u, model[:100], "inside" if inside else "outside", cats,
                              key_env, str(note)[:200], round(self._clock(), 3), actor, bool(key) or kept is not None, role_list)
            if key:
                self._keep_key(a.id, key)                                 # the key first: no authorization ever names a key that is not kept
            try:
                self._retry_held(lambda: self._write(rows + [a]))       # the settings file, as new on a first Authorize as the key file (W-2)
            except OSError as e:
                if key:
                    self._forget_key(a.id)
                raise self._not_written(e, "settings", "settings_not_saved", a.id) from None
            except BaseException:
                if key:
                    self._forget_key(a.id)
                raise
            for r in replaced:
                if r.key_stored and r is not kept:
                    self._forget_key(r.id)
        return a, replaced

    def _key_file_there(self, a: "Authorization") -> bool:
        """Whether the kept key of ``a`` still has its encrypted file (known with the store open or closed, without reading the key). True when
        the credential store cannot tell (one without ``file_kept``, or a folder that cannot be looked into)."""
        kept = getattr(self.credentials, "file_kept", None)
        try:
            return not (callable(kept) and kept(credential_name(a.id)) is False)
        except Exception:                                           # noqa: BLE001 - a file that cannot be looked at is not said to be gone
            return True

    @staticmethod
    def _kept_reference(replaced: List["Authorization"], key: str, key_env: str,
                        forget_key: bool) -> Tuple[Optional["Authorization"], Optional["Authorization"]]:
        """The credential reference a re-authorized address and model keeps (B8-01 S8, N-L8): ``(row with a kept key, None)``, ``(None, row
        whose key is read from a variable)`` or ``(None, None)``. Kept unless the request replaces it (a new key, a key variable) or removes it
        (``forget_key``); the key is never read for it."""
        if key or key_env or forget_key:
            return None, None
        kept = next((r for r in replaced if r.key_stored), None)
        if kept is not None:
            return kept, None
        return None, next((r for r in replaced if r.key_env), None)

    @staticmethod
    def _held(e: BaseException) -> bool:
        """A Windows sharing violation or refused access on a file another program holds (an antivirus scan of a new file): it passes once
        the holder lets go. A POSIX permission problem (no ``winerror``) does not, and is not waited for."""
        return isinstance(e, PermissionError) and getattr(e, "winerror", None) in (5, 32, 33)

    def _retry_held(self, op: Callable[[], None]) -> None:
        """Run ``op``, trying again for a few seconds (WRITE_WAITS_S) while its file is held (:meth:`_held`); the last error is raised."""
        waits = list(WRITE_WAITS_S)
        while True:
            try:
                op()
                return
            except OSError as e:
                if not (self._held(e) and waits):
                    raise
                time.sleep(waits.pop(0))

    def _not_written(self, e: OSError, what: str, code: str, auth_id: str, action: str = "Authorize") -> ContextError:
        why = (f"another program, often an antivirus scan, held the new {what} file, or access to it was refused" if self._held(e) else
               f"the {what} file could not be written (the disk is full or read-only, or the folder cannot be used)")
        _log.warning("model egress: %s for %s not written: %s", what, auth_id, type(e).__name__)
        done = "Nothing was authorized and nothing was saved" if action == "Authorize" else "Nothing was revoked; the address is still authorized"
        return ContextError(code, f"The {'key was not kept' if what == 'key' else 'settings were not saved'}: {why}. {done}. {action} again "
                                  "to retry.")

    def _keep_key(self, auth_id: str, secret: str) -> None:
        """Write the key into the credential store, or raise ContextError ``key_not_kept`` with words that say so: never a bare error, which the
        page can only show as "error 500" (Windows audit W-2). A new file that an antivirus scan holds is tried again for a few seconds; a key
        file half-written is never left (atomic write), and one that landed before a later attempt failed is removed."""
        from agentic_os.desktop_credentials import CredentialsUnavailable
        try:
            self._retry_held(lambda: self.credentials.put(credential_name(auth_id), secret))
        except CredentialsUnavailable as e:
            raise ContextError("credentials_unavailable", str(e)) from None
        except OSError as e:
            self._forget_key(auth_id)
            raise self._not_written(e, "key", "key_not_kept", auth_id) from None

    # ── who is told about a change (the suite's generated environment, agentic_os/installation_config.py) ──────────
    _listeners: List[Callable[["ModelEgress"], None]] = []

    @classmethod
    def on_change(cls, fn: Callable[["ModelEgress"], None]) -> None:
        """Call ``fn(egress)`` after every authorize and revoke (in this process). A listener's failure never undoes the change."""
        if fn not in cls._listeners:
            cls._listeners.append(fn)

    def _notify(self) -> None:
        """Tell every listener. A listener's failure never undoes the change, but it is never silent either: it is logged (its kind, never a
        value) and audited, so that a file a listener keeps (the suite's model.env) cannot quietly fall behind. The suite's generated
        environment (agentic_os/installation_config.py) is always told, in every process, whether or not anything registered a listener."""
        from agentic_os.installation_config import on_models_changed
        for fn in [on_models_changed] + [f for f in type(self)._listeners if f is not on_models_changed]:
            try:
                fn(self)
            except Exception as e:                                  # noqa: BLE001
                _log.warning("a model-egress listener failed after a change: %s", type(e).__name__)
                try:
                    self.audit("listener_failed", error=type(e).__name__)
                except Exception:                                   # noqa: BLE001 - the audit failing too is logged above already
                    pass

    def _forget_key(self, auth_id: str) -> None:
        try:
            if self.credentials_state()["available"]:
                self.credentials.delete(credential_name(auth_id))
        except Exception:                                           # noqa: BLE001 - forgetting a key never breaks the change around it
            pass

    def find(self, auth_id: str) -> Optional[Authorization]:
        return next((a for a in self.list() if a.id == auth_id), None)

    def _key_for(self, a: Authorization) -> Optional[str]:
        """The key to send to ``a``: from its named variable, or from the credential store. None: it has a kept key that cannot be read now."""
        if a.key_stored:
            try:
                return self.credentials.get(credential_name(a.id)) if self.credentials_state()["available"] else None
            except Exception:                                       # noqa: BLE001
                return None
        env = os.environ if self._environ is None else self._environ
        return env.get(a.key_env, "") if a.key_env else ""

    def revoke(self, auth_id: str, *, actor: str = "person") -> bool:
        files.ensure_private_dir(self.dir)
        with locks.file_lock(str(self._lock), timeout=10.0):
            rows, st = self._read()
            keep = [r for r in rows if r.id != auth_id]
            if st == "corrupt" or len(keep) == len(rows):
                return False
            try:
                self._retry_held(lambda: self._write(keep))             # a held settings file is said, never a bare 500 (W-2 review)
            except OSError as e:
                raise self._not_written(e, "settings", "settings_not_saved", auth_id, action="Revoke") from None
            if any(r.key_stored for r in rows if r.id == auth_id):
                self._forget_key(auth_id)
        self.audit("revoke", endpoint=auth_id, actor=actor)
        self._notify()
        return True

    # ── the decision ──────────────────────────────────────────────────────────────────────────────────────
    def decide(self, categories: Iterable[str], *, data_use: Any = None, role: str = "", named_only: bool = False) -> Decision:
        """``data_use`` (optional): a ``DataUseCheck`` naming provider-labelled data that would go with the request. The person's
        authorization is necessary, not sufficient: the provider's terms must also allow that data to reach this endpoint. ``role`` (optional):
        only an endpoint that may serve this role is eligible (:meth:`Authorization.serves`): one that names it first, then one that names no role
        (never with ``named_only``). An endpoint that names other roles only is never used for it."""
        need = tuple(c for c in CATEGORIES if c in set(categories))
        if not need:
            return Decision(False, "nothing to send")
        rows = [a for a in self.list() if set(need) <= set(a.categories)]
        rows = [a for a in rows if not a.needs_consent]           # an endpoint whose boundary changed waits for consent again (review C-4)
        if role:
            rows = [a for a in rows if a.serves(role, named_only=named_only)]
        if not rows:
            who = f" for {ROLE_WORDS.get(role, role)}" if role else ""
            return Decision(False, "no endpoint is authorized" + who + " to receive: " + ", ".join(CATEGORY_WORDS[c] for c in need), categories=need)
        # Which authorized address serves the question is decided HERE, not left to the router: an address inside the person's network first (as before), then the
        # one the app is configured with, then the most recently authorized (then by id), never an arbitrary one. The others stay authorized but are not used.
        env = os.environ if self._environ is None else self._environ
        configured = {normalize_base(env[n]) for n in ENV_ENDPOINTS if (env.get(n) or "").strip()}
        rows = sorted(rows, key=lambda a: (bool(role) and role not in a.roles, a.boundary != "inside", a.url not in configured, -a.authorized_at, a.id))[:1]
        endpoints, by_model = [], {}
        for a in rows:
            ceiling = max((CLASSIFICATION[c] for c in a.categories), key=lambda d: d.rank)
            me = ModelEndpoint(model_id=a.id, provider="authorized", boundary=ExecutionBoundary.IN_BOUNDARY if a.boundary == "inside" else ExecutionBoundary.EXTERNAL,
                               accepts=ceiling, network_route=a.url, external_data_processor=a.boundary == "outside")
            endpoints.append(me)
            by_model[a.id] = a
        # the person's authorization of an outside endpoint IS the deliberate choice that "open" mode names; with none, nothing outside is even eligible
        mode = PrivacyMode.OPEN if any(a.boundary == "outside" for a in rows) else PrivacyMode.STRICT_PRIVATE
        router = GovernedModelRouter(endpoints, mode=mode)
        try:
            chosen = router.require_route(ModelRequest(task="sidekick", task_class=TaskClass.BUSINESS_REASONING, classifications=tuple(CLASSIFICATION[c] for c in need)))
        except RoutingRefused as e:
            return Decision(False, str(e), categories=need)
        picked = by_model[chosen.model_id]
        if data_use is not None:                                                # provider terms are checked on top of the person's say-so
            d = data_use.check_model_egress("in_boundary_model" if picked.boundary == "inside" else "external_model", picked.id)
            if not d.allowed:
                return Decision(False, f"the provider's terms do not allow that data to reach this endpoint: {d.reason}", categories=need)
        return Decision(True, "authorized by you", picked, need)

    def for_role(self, role: str, *, data_use: Any = None, named_only: bool = False) -> Decision:
        """The endpoint ``role`` uses (:data:`ROLES`): the decision for the role's categories among the endpoints that may serve the role.
        ``named_only``: only an endpoint that names the role (for copying its key elsewhere)."""
        if role not in ROLE_CATEGORIES:
            return Decision(False, "not a role")
        return self.decide(ROLE_CATEGORIES[role], data_use=data_use, role=role, named_only=named_only)

    def key_for(self, a: Authorization) -> Optional[str]:
        """The key to send to ``a`` now (``""``: none needed; None: a kept key that cannot be read now). For a reader in this process only:
        never shown, logged or returned by a route."""
        return self._key_for(a)

    @staticmethod
    def key_blocked(a: Authorization) -> bool:
        """Whether a key of ``a`` (kept or named) must not be sent to it: an address outside the person's network reached over plain http://
        (B8-01 F5). Then nothing is sent there (:data:`HTTPS_REQUIRED`). Decided from the saved row only; no key is read for it."""
        return a.boundary == "outside" and (a.key_stored or bool(a.key_env)) and not key_may_travel(a.url)

    def env_key_unset(self, a: Authorization) -> bool:
        """Whether ``a`` reads its key from a variable that is not set (or empty) for this app: its key is missing (:meth:`key_state`), and
        nothing is sent to it without one (B8-01 F1)."""
        return bool(a.key_env) and not a.key_stored and not (self._env().get(a.key_env) or "").strip()

    def env_key_missing(self, name: str, *, where: str = "the API key field", then: str = "then save this address again") -> str:
        """What is said when a key is to be read from the variable ``name`` and it is not set for this app (B8-01 W-3): the variable, then
        :meth:`env_key_remedy`."""
        return f"the variable {name} is not set for this app. " + self.env_key_remedy(where=where, then=then)

    def env_key_remedy(self, *, where: str = "the API key field", then: str = "then save this address again") -> str:
        """How a key named by a variable that is not set can reach this app: how the variable can be set here and, when this app can keep a
        key itself, to enter the key in ``where`` instead."""
        words = self._env_words()
        if self.credentials_state()["available"]:
            words += (" Or enter" if self.env_keys_reach() else " Enter") + f" its key in {where} instead, {then}."
        return words

    # ── one status for every screen (B8-01): what is selected, whether its key can be used, and that in words ─────────────
    def key_state(self, a: Authorization, *, cs: Optional[Dict[str, Any]] = None) -> str:
        """One of :data:`KEY_STATES` for ``a``. Reads a kept key only to know whether the open store holds it (a local read, no prompt); the
        key is never returned, logged or kept. While the store is closed the item is not read: that is ``inaccessible``, unless the key's
        encrypted file is gone (B8-01 N-FD1), which is known without the store's key: then ``missing``, never "saved, but it cannot be read"."""
        if a.key_stored:
            cs = cs if cs is not None else self.credentials_state()
            if not cs.get("available"):
                return "inaccessible" if self._key_file_there(a) else "missing"
            try:
                held = bool(self.credentials.get(credential_name(a.id)))
            except Exception:                                       # noqa: BLE001 - an item that cannot be read is missing, nothing more
                held = False
            return "readable" if held else "missing"
        if a.key_env:
            return "readable" if (self._env().get(a.key_env) or "").strip() else "missing"
        return "none_needed"

    @staticmethod
    def _named(a: Authorization) -> str:
        return f"{a.url} ({a.model})" if a.model else a.url

    @staticmethod
    def _remove_key_step(cs: Dict[str, Any]) -> str:
        """How the key saved for an address is removed while the address is kept (the box of Settings › Models, shown while the store is open)."""
        step = f"tick “{REMOVE_KEY_BOX}” in Settings › Models, then Authorize this address again"
        return step if cs.get("available") else step + " (the box is shown while the app's credential store is open)"

    def kept_key_refused(self, *, cs: Optional[Dict[str, Any]] = None, a: Optional[Authorization] = None) -> str:
        """The refusal of a saved key kept for a plain-http address outside this computer's network (B8-01 F5), with the way to keep the address
        without its key (N-A2). For a row ``a`` whose key is read from a variable (kept as well, N-L8), the remove box is not shown (Settings
        shows it for a saved key only): the way is to revoke the address and authorize it again with no key."""
        if a is not None and not a.key_stored and a.key_env:
            return f"{HTTPS_REQUIRED} Its key is read from the variable {a.key_env}. To keep this address without it, {_REVOKE_STEP}."
        return f"{HTTPS_REQUIRED} To keep this address without its key, {self._remove_key_step(cs or self.credentials_state())}."

    def https_remedy(self, a: Authorization, *, cs: Optional[Dict[str, Any]] = None) -> str:
        """What the person can do about an endpoint whose key may not travel to it (problem ``https_required``, :meth:`key_blocked`): its https://
        address, or, for a server that needs no key, the address without its key. Opening the store does not help, so it is not offered. A key
        variable is kept when the address is authorized again (N-L8), so the way without it is Revoke first."""
        if a.key_stored:
            return ("Use the server's https:// address in Settings › Models or, if the server needs no key, remove its saved key: "
                    f"{self._remove_key_step(cs or self.credentials_state())}.")
        return f"Use the server's https:// address in Settings › Models or, if the server needs no key, {_REVOKE_STEP}."

    @staticmethod
    def consent_blocked(a: Authorization) -> bool:
        """Whether ``a`` needs confirming again and confirming it would be refused by the https rule (B8-01 W-N1, N-L11): a key is kept or named
        for it (and kept on Confirm again) and its address is plain http:// outside this computer's network. "Confirm it again" alone is then
        a dead end, so its words give the way that works (:meth:`consent_remedy`). Decided from the saved row only."""
        return a.needs_consent and (a.key_stored or bool(a.key_env)) and not key_may_travel(a.url)

    def consent_remedy(self, a: Authorization, *, cs: Optional[Dict[str, Any]] = None) -> str:
        """What a row that needs confirming again says the person can do: :data:`CONFIRM_AGAIN`, or for one whose key could not be kept there
        (:meth:`consent_blocked`) why not and :meth:`https_remedy`."""
        if not self.consent_blocked(a):
            return CONFIRM_AGAIN
        return f"It cannot be confirmed with its key: {_HTTPS_CANNOT_ANSWER}. {self.https_remedy(a, cs=cs)}"

    def consent_words(self, a: Authorization, *, cs: Optional[Dict[str, Any]] = None) -> str:
        """What is said of a row that needs confirming again, wherever it is said (its row, Test, the model list): :data:`NEEDS_CONSENT`, and for
        one whose key could not be kept there how it can be confirmed (B8-01 W-N1, N-R1), never only "authorize it again"."""
        return NEEDS_CONSENT + (" " + self.consent_remedy(a, cs=cs) if self.consent_blocked(a) else "")

    def _problem_words(self, a: Authorization, problem: Optional[str], *, cs: Optional[Dict[str, Any]] = None) -> str:
        """What an endpoint's row may say of its problem (none: "")."""
        if problem == "needs_consent":
            return self.consent_words(a, cs=cs)
        if problem == "https_required":
            return f"Nothing is sent to it: {_HTTPS_CANNOT_ANSWER}. {self.https_remedy(a, cs=cs)}"
        if problem == "key_inaccessible":
            return f"Its key is saved, but it cannot be read now ({_STORE_CLOSED}). {KEY_NOT_REMOVED}"
        if problem == "key_missing":
            if not a.key_stored:
                return f"Its key is missing: the variable {a.key_env} is not set for this app."
            return f"Its key is missing. {self.key_missing_remedy(cs)}"
        return ""

    def key_missing_remedy(self, cs: Optional[Dict[str, Any]] = None) -> str:
        """What to do about a kept key that is missing: :data:`KEY_MISSING_REMEDY`; while the credential store is closed (its file is gone,
        B8-01 N-FD1) a key cannot be entered until the store opens, so that comes first, with the store's own remedy."""
        cs = cs if cs is not None else self.credentials_state()
        if cs.get("available"):
            return KEY_MISSING_REMEDY
        how = (cs.get("remedy") or (cs.get("words") if cs.get("problem") == "key_mismatch" else "")
               or "Open the app from its launcher window (Start & open), so that it can open its credential store.")
        return f"It can be entered again in Settings › Models once the app's credential store is open; it is not open now. {how}"

    def cannot_answer(self, a: Authorization, problem: Optional[str]) -> str:
        """Why a selected endpoint cannot answer now, as the end of "…, but it cannot answer now: " ("" when it has no problem)."""
        if problem == "https_required":
            return _HTTPS_CANNOT_ANSWER
        if problem == "key_inaccessible":
            return f"its key cannot be read ({_STORE_CLOSED})"
        if problem == "key_missing":
            return (f"its key is missing: the variable {a.key_env} is not set for this app" if not a.key_stored else
                    "its key is missing: enter it again in Settings › Models" if self.credentials_state().get("available") else
                    "its key is missing, and the app's credential store is not open, so it cannot be entered again yet")
        if problem == "needs_consent":
            return "its address needs your confirmation again in Settings › Models"
        return ""

    def model_status(self, role: str = "sidekick", *, named_only: bool = False) -> Dict[str, Any]:
        """The one status every screen shows for ``role`` (B8-01). ``selected``: the endpoint routing picks for the role (unchanged, :meth:`for_role`;
        configuration, never a claim that it answers). ``answering``: the selected endpoint when it can be used now (its key is readable or none
        is needed, it needs no consent, and its key may travel to it), else None. ``problem``: None, ``https_required`` (a key kept or named for
        a plain-http address outside this computer's network, :meth:`key_blocked`: nothing is sent there, whatever the store's state, so it comes
        before ``key_inaccessible`` and ``key_missing``), ``key_inaccessible``, ``key_missing`` or ``needs_consent``. ``words``: one sentence any
        screen may show as it is (when there is a ``remedy`` it ends with it, so a screen never says it twice). ``remedy``: what the person can do, or None.
        ``endpoints``: per id, ``selected``, ``key`` (:data:`KEY_STATES`), ``usable``, ``problem`` and ``problem_words``. Nothing is probed: a
        model server's reachability is said only by Test. Never a key."""
        rows, st = self._read()
        cs = self.credentials_state()
        d = self.for_role(role, named_only=named_only) if role in ROLE_CATEGORIES else Decision(False, "not a role")
        sel = d.authorization if d.permitted and d.authorization is not None else None
        endpoints: Dict[str, Dict[str, Any]] = {}
        by_id: Dict[str, Authorization] = {}
        for a in rows:
            ks = self.key_state(a, cs=cs)
            # a key that may not travel to the address (B8-01 N-A1): nothing is sent there, so it cannot answer whether or not the key can be read
            problem = "needs_consent" if a.needs_consent else "https_required" if self.key_blocked(a) else _KEY_PROBLEM.get(ks)
            endpoints[a.id] = {"selected": sel is not None and a.id == sel.id, "key": ks, "usable": problem is None, "problem": problem,
                               "problem_words": self._problem_words(a, problem, cs=cs)}
            by_id[a.id] = a
        who = ROLE_WORDS.get(role, role)
        out: Dict[str, Any] = {"selected": None, "answering": None, "problem": None, "remedy": None, "endpoints": endpoints}
        if st == "corrupt":
            out["words"] = "The model settings cannot be read, so no model is used. Open Settings › Models and choose the model again."
            return out
        if sel is None or sel.id not in endpoints:
            need = set(ROLE_CATEGORIES.get(role, ()))
            chosen = [a for a in rows if a.serves(role, named_only=named_only) and need and need <= set(a.categories)]
            if chosen and all(a.needs_consent for a in chosen):
                # the words end with the remedy, so a screen that adds the remedy when the words lack it says it once (B8-01 N-C1). When no
                # chosen row can be confirmed with its key (W-N1), the remedy says the way that works instead of "Confirm it again"
                blocked = [a for a in chosen if self.consent_blocked(a)]
                remedy = self.consent_remedy(blocked[0], cs=cs) if len(blocked) == len(chosen) else CONFIRM_AGAIN
                out.update(problem="needs_consent", remedy=remedy,
                           words=(f"The model you chose for {who} needs your confirmation again: its address no longer counts as inside your "
                                  f"network, and nothing is sent to it, or to any other model, until then. {remedy}"))
            else:
                out["words"] = f"No model is selected for {who}."
            return out
        e, a = endpoints[sel.id], by_id[sel.id]
        out.update(selected=sel.id, answering=sel.id if e["usable"] else None, problem=e["problem"])
        if e["problem"] is None:
            out["words"] = f"Your questions go to {self._named(a)}." if role == "sidekick" else f"{self._named(a)} is selected for {who}."
        elif e["problem"] == "https_required":                          # never the store's remedy: opening it does not make it answer (N-A1)
            remedy = self.https_remedy(a, cs=cs)
            out.update(remedy=remedy, words=f"{self._named(a)} is selected, but it cannot answer now: {self.cannot_answer(a, e['problem'])}. {remedy}")
        elif e["problem"] == "key_inaccessible":
            remedy = (reading_remedy(cs.get("remedy") or "") or (cs.get("words") if cs.get("problem") == "key_mismatch" else "")
                      or "Open the app from its launcher window (Start & open), so that it can open its credential store.")
            out.update(remedy=remedy, words=f"{self._named(a)} is selected, but it cannot answer now: {self.cannot_answer(a, e['problem'])}. {remedy}")
        elif not a.key_stored:                                          # key_missing (needs_consent is never selected: decide skips it)
            out.update(remedy=self._env_words(), words=f"{self._named(a)} is selected, but {self.cannot_answer(a, e['problem'])}.")
        else:                                                           # the words end with the remedy, so a screen never says it twice (C2)
            remedy = self.key_missing_remedy(cs)
            out.update(remedy=remedy, words=f"{self._named(a)} is selected, but its key is missing. {remedy}")
        return out

    def endpoint_views(self, status: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        """Every endpoint's public form with its status fields (:meth:`model_status`), for the screens and their APIs. ``serves_questions`` and
        ``in_use`` (older readers) are true only for the selected endpoint that can be used now, never for one whose key cannot be used."""
        st = status if status is not None else self.model_status("sidekick")
        out = []
        for a in self.list():
            e = st["endpoints"].get(a.id) or {"selected": False, "key": self.key_state(a), "usable": False, "problem": None, "problem_words": ""}
            ok = bool(e["selected"] and e["usable"])
            out.append({**a.public(), "selected": bool(e["selected"]), "key": e["key"], "usable": bool(e["usable"]), "problem": e["problem"],
                        "problem_words": e["problem_words"], "serves_questions": ok, "in_use": ok})
        return out

    def status_fields(self, status: Dict[str, Any]) -> Dict[str, Any]:
        """The top-level status fields of a screen's answer (``serving`` keeps its meaning: the selected endpoint)."""
        return {"serving": status["selected"], "selected": status["selected"], "answering": status["answering"],
                "selected_problem": status["problem"], "selected_words": status["words"], "selected_remedy": status["remedy"]}

    def list_models(self, *, url: Any = None, key: Any = None, auth_id: str = "", allow_external: bool = False, timeout: float = 10.0,
                    no_key_words: str = "") -> Dict[str, Any]:
        """The models an address serves (``GET /v1/models``), for a screen that lets the person pick one. ``auth_id``: an authorized endpoint
        (its address and its key). Else ``url`` and an optional ``key`` that is used for this one request and not kept. An address outside the
        person's trust boundary is asked only with ``allow_external`` (the person confirmed that this address is outside and may be asked), the
        same confirmation that authorizing it needs."""
        if auth_id:
            a = self.find(auth_id)
            if a is None:
                return {"ok": False, "models": [], "words": "That model address is not authorized here (it may have been revoked)."}
            if a.needs_consent:                 # with the way that works when it cannot be confirmed with its key (B8-01 N-R1)
                return {"ok": False, "models": [], "words": self.consent_words(a)}
            if self.key_blocked(a):
                return {"ok": False, "models": [], "words": HTTPS_REQUIRED}
            k = self._key_for(a)
            if k is None:
                return {"ok": False, "models": [], "words": self._kept_key_unreadable(a)}
            return list_models(a.url, k, timeout=timeout, no_key_words=self.key_help(a.key_env, url=a.url))
        u = _clean_url(url)
        if key is not None and not isinstance(key, str):
            raise ContextError("bad_key", "The key must be text.")
        k = (key or "").strip()
        if k and (len(k) > MAX_KEY or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7f for ch in k)):
            raise ContextError("bad_key", "That does not look like a key: it has spaces, line breaks or control characters, or is too long.")
        if k:
            p = urlparse(u)
            if p.scheme != "https" and not plain_http_allowed(p.hostname or ""):
                raise ContextError("https_required", HTTPS_REQUIRED)
        if allow_external is not True and not self._in_boundary(u):
            raise ContextError("external_not_allowed", "That address is outside your trust boundary. Confirm that it may be asked (the same "
                                                       "confirmation as for authorizing it), then list its models.")
        return list_models(u, k, timeout=timeout, no_key_words=no_key_words or self.key_help(url=u))

    @staticmethod
    def closed_words(cs: Dict[str, Any]) -> str:
        """The closed store's words where its remedy (``cs["remedy"]``) follows them: the reason only, so that one remedy is said, not two
        (B8-01 N-D8: "Open the app from its launcher window …" then "To read the saved key: press Start & open …"). Other words as they are."""
        from agentic_os.desktop_credentials import UNAVAILABLE_REASON
        words = str(cs.get("words") or "")
        return UNAVAILABLE_REASON if cs.get("remedy") and words.startswith(UNAVAILABLE_REASON) else words

    def _kept_key_unreadable(self, a: Authorization) -> str:
        """A key is kept for ``a`` and none can be sent now, in the words of its :meth:`key_state` (B8-01 N3): ``missing`` (the open store does not
        hold it) says it is missing and to enter it again; ``inaccessible`` (the store is closed) says it cannot be read now and how to open the
        store, never to enter it again (that is not possible while the store is closed either). The two never share words."""
        cs = self.credentials_state()
        if self.key_state(a, cs=cs) == "missing":
            return f"The key kept for this address is missing. {self.key_missing_remedy(cs)}"
        return ("The key kept for this address cannot be read now: " + (self.closed_words(cs) or "this app's credential store is not open.")
                + (" " + reading_remedy(cs["remedy"]) if cs.get("remedy") else ""))

    def check_before_save(self, url: Any, *, model: str = "", key: Any = None, key_env: str = "", keep_key: bool = False,
                          allow_external: bool = False, timeout: float = 15.0, forget_key: bool = False) -> Dict[str, Any]:
        """What Save does before it keeps an endpoint: ask the address for its models (``GET /v1/models``) and, when a model is named (every role
        chats with it), make one short chat request to it. ``{"ok", "words", "models": {...}, "chat": {...} | None}``; nothing is kept and
        nothing the server says is shown back but the model ids. The key is the one typed, else the named variable's, else the one kept for this
        address and model (kept by default, as :meth:`authorize` keeps it; ``keep_key`` means the same; not with ``forget_key``). A kept key that
        cannot be read now is said, and the address is not asked without it. Raises ContextError for an address or key that may not be asked at
        all (as listing does)."""
        u = _clean_url(url)
        if key_env and _KEY_ENV.match(str(key_env)) and not key_may_travel(u) and not (isinstance(key, str) and key.strip()):
            raise ContextError("https_required", HTTPS_REQUIRED)            # as authorize refuses it (B8-01 N-A4), before anything is asked
        k = key
        if not (isinstance(k, str) and k.strip()):
            k = ""
            same = [r for r in self.list() if r.url == u and r.model == str(model or "")]
            # the reference authorize keeps (B8-01 S8, N-L8): a kept key, else a key variable
            old, old_env = self._kept_reference(same, "", str(key_env or ""), bool(forget_key))
            if (old is not None or old_env is not None) and not key_may_travel(u):
                # the same refusal whether or not the store is open now (B8-01 F5): the saved key would not be kept for this address
                raise ContextError("https_required", self.kept_key_refused(a=old or old_env))
            if old_env is not None:
                key_env = old_env.key_env                                 # the test sends what the kept variable holds, as the saved row will
            if old is not None:
                k = self._key_for(old)
                if not k:
                    words = "The model was not asked: " + self._kept_key_unreadable(old) + (
                        "" if self.key_state(old) == "missing" else " The saved key stays with this address either way.")
                    return {"ok": False, "words": words, "models": {"ok": False, "models": [], "words": words}, "chat": None}
            elif key_env:
                env = os.environ if self._environ is None else self._environ
                k = env.get(str(key_env), "") if _KEY_ENV.match(str(key_env)) else ""
        help_words = self.key_help(str(key_env or ""), url=u)
        listed = self.list_models(url=u, key=k, allow_external=allow_external, timeout=timeout, no_key_words=help_words)
        chat = probe_chat(u, str(model), k, timeout=timeout, no_key_words=help_words) if model else None
        if not listed.get("ok"):
            words = "The address did not answer like a model server: " + listed["words"]
        elif chat is not None and not chat["ok"]:
            words = "The model list answered, but the model did not: " + chat["words"]
        elif model and listed.get("models") and model not in listed["models"]:
            words = f"The model answered, though the server does not list {model!r}." if chat else f"The server does not list {model!r}."
        else:
            words = "The model answered." if chat else listed["words"]
        ok = bool(listed.get("ok")) and (chat is None or bool(chat["ok"]))
        return {"ok": ok, "words": words, "models": listed, "chat": chat}

    def _env_key_name(self, address_var: str) -> str:
        """The variable whose key the readers of ``address_var`` send with it (its family only), or "": the name, never the value. Exactly as
        they choose it: the first variable that has a value, and none when that value is a keyless placeholder ("EMPTY"), never a later one
        (review of #1262: REDEVOPS_LLM_API_KEY=EMPTY with an OPENAI_API_KEY for other tools must not offer that key to this address)."""
        env = os.environ if self._environ is None else self._environ
        if address_var == "REDEVOPS_LLM_BASE_URL":
            from agentic_os import llm_env
            return llm_env.read(env).api_key_from
        for n in ENV_FAMILY.get(address_var, ("", ()))[1]:
            v = (env.get(n) or "").strip()
            if v:
                return "" if v in _NO_KEY else n
        return ""

    def environment(self) -> List[Dict[str, str]]:
        """The addresses configured through environment variables (an installation upgraded from 0.1.11 has them): each with its state, the
        model its family names (``model``), and the NAME of the variable that holds its key (``key_env``), so that Authorize can fill them in
        and offer to move that key into the credential store (Windows audit W-4). Once a key is kept for that address, ``key_env_words`` says
        the variable may be removed: this app never changes a person's environment variables itself."""
        env = os.environ if self._environ is None else self._environ
        rows = self.list()
        authorized = {a.url for a in rows}
        kept = {a.url for a in rows if a.key_stored}
        out: List[Dict[str, str]] = []
        for n in ENV_ENDPOINTS:
            if not (env.get(n) or "").strip():
                continue
            url = normalize_base(env[n])
            e = {"name": n, "url": url, "state": "authorized" if url in authorized else "configured, not authorized: nothing is sent to it",
                 "model": (env.get(ENV_FAMILY[n][0]) or "").strip()[:200], "key_env": self._env_key_name(n)}
            if e["key_env"] and url in kept:
                e["key_env_words"] = (f"The key for this address is now kept encrypted by this app, which no longer needs the variable "
                                      f"{e['key_env']}: you can remove it if nothing else of yours uses it. This app never changes your "
                                      "environment variables itself.")
            elif e["key_env"] and self.credentials_state()["available"]:
                e["key_env_words"] = (f"Its key is in the variable {e['key_env']}. Authorize moves a copy of it into this app's encrypted store; "
                                      "the variable itself is left as it is.")
            out.append(e)
        return out

    def key_from_environment(self, url: Any, name: Any) -> str:
        """The key held by the variable ``name``, for moving it into the credential store when ``url`` is authorized: only the key variable of an
        address configured through the environment and equal to ``url`` (never an arbitrary variable). The value goes to the store, never back."""
        u = _clean_url(url)
        env = os.environ if self._environ is None else self._environ
        for n in ENV_ENDPOINTS:
            if (env.get(n) or "").strip() and normalize_base(env[n]) == u and name and self._env_key_name(n) == name:
                return (env.get(str(name)) or "").strip()
        raise ContextError("bad_key_env", "Only the key variable of an address configured for this app can be moved into its store, for that "
                                          "address.")

    # ── the call, audited ─────────────────────────────────────────────────────────────────────────────────
    def chat_model(self, decision: Decision, *, parts: Dict[str, int]):
        """A ChatModel for the authorized endpoint of ``decision``: one attempt, audited, the key read from its named variable only now."""
        from agentic_os.sidekick_assistant import OpenAICompatModel
        a = decision.authorization
        assert a is not None and decision.permitted
        try:                                    # a person (or a test) may shorten or lengthen the wait; a bad value keeps the default
            timeout = min(max(float(os.environ.get("AGENTIC_OS_MODEL_TIMEOUT", "") or 60.0), 1.0), 600.0)
        except ValueError:
            timeout = 60.0
        inner: Any = None
        if self.key_blocked(a):                 # a key never goes over plain http:// to an address outside the network (F5)
            key, inner = None, _NoKey("https_required")
        elif self.env_key_unset(a):             # its variable is not set: the key is missing, and nothing is sent without it (F1)
            key, inner = None, _NoKey()
        else:
            key = self._key_for(a)
        if key is None:                         # a kept key that cannot be read now: nothing is sent without it
            inner = inner or _NoKey()
        else:
            inner = OpenAICompatModel(a.url, a.model, api_key=key, timeout=timeout)
        egress = self

        class _Audited:
            last_call: Dict[str, Any] = {}

            def context_window(self) -> int:
                """The window the endpoint reports for its model (0: unknown). Reads only; nothing of the person's is sent."""
                f = getattr(inner, "context_window", None)
                return int(f()) if callable(f) else 0

            @property
            def max_tokens(self) -> int:
                return int(getattr(inner, "max_tokens", 0) or 0)

            @max_tokens.setter
            def max_tokens(self, n: int) -> None:
                if hasattr(inner, "max_tokens"):
                    inner.max_tokens = int(n)

            def complete(self, system: str, user: str) -> str:
                payload = (system + "\n\x00\n" + user).encode("utf-8")
                egress.audit("send", endpoint=a.id, boundary=a.boundary, categories=",".join(decision.categories), bytes=len(payload),
                             sha256=hashlib.sha256(payload).hexdigest(), **{f"n_{k}": v for k, v in parts.items()})
                out = inner.complete(system, user)
                self.last_call = dict(getattr(inner, "last_call", {}) or {})
                lc = self.last_call
                egress.audit("reply" if out else "no_reply", endpoint=a.id, reason=str(lc.get("reason", "")), finish=str(lc.get("finish", "")),
                             prompt_tokens=int(lc.get("prompt_tokens", 0) or 0), completion_tokens=int(lc.get("completion_tokens", 0) or 0), ms=int(lc.get("ms", 0) or 0), calls=int(lc.get("calls", 1) or 1))
                return out
        return _Audited()

    # ── one minimal real request, for a "Test" button ─────────────────────────────────────────────────────
    def test(self, auth_id: str, *, timeout: float = 20.0, actor: str = "person") -> Dict[str, Any]:
        """Send one minimal chat request (no content of the person's: a fixed one-line prompt) to the authorized endpoint ``auth_id`` and say in plain
        words whether a model answered: ``{"ok": bool, "words": str, "status": int or None, "ms": int}``. Nothing the server answers is shown back."""
        a = self.find(auth_id)
        if a is None:
            return {"ok": False, "words": "That model address is not authorized here (it may have been revoked).", "status": None, "ms": 0}
        if a.needs_consent:                     # with the way that works when it cannot be confirmed with its key (B8-01 N-R1)
            return {"ok": False, "words": self.consent_words(a), "status": None, "ms": 0}
        if self.key_blocked(a):
            return {"ok": False, "words": HTTPS_REQUIRED, "status": None, "ms": 0}
        if self.env_key_unset(a):               # nothing is sent without the key; the variable is named, never only the key field (W-3)
            return {"ok": False, "words": "No key was sent: " + self.env_key_missing(a.key_env), "status": None, "ms": 0}
        key = self._key_for(a)
        if key is None:
            return {"ok": False, "words": self._kept_key_unreadable(a), "status": None, "ms": 0}
        out = probe_chat(a.url, a.model, key, timeout=timeout, no_key_words=self.key_help(a.key_env, url=a.url))
        self.audit("test", endpoint=a.id, ok=bool(out["ok"]), status=int(out["status"] or 0), ms=int(out["ms"]), actor=actor)
        return out

    def audit(self, event: str, *, strict: bool = False, **kw: Any) -> None:
        """Append one audit line. ``strict``: raise OSError when it cannot be written (the caller then sends nothing)."""
        rec = {"ts": round(self._clock(), 3), "event": event, **{k: v for k, v in kw.items() if isinstance(v, (str, int, float, bool))}}
        try:
            files.locked_append(self.audit_path, json.dumps(rec, sort_keys=True) + "\n")
        except OSError:
            if strict:
                raise


class _NoKey:
    """Stands in for the model when the endpoint's key cannot be sent (a kept key that cannot be read, a key variable that is not set:
    ``key_unavailable``; plain http:// outside the network: ``https_required``): nothing is sent, the answer is empty, the reason is recorded."""

    def __init__(self, reason: str = "key_unavailable"):
        self.last_call: Dict[str, Any] = {"reason": reason, "calls": 0}

    def complete(self, system: str, user: str) -> str:
        return ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a: Any, **kw: Any) -> None:      # a redirect is reported, never followed (a key must not travel elsewhere)
        return None


def _opener(*, proxies: Optional[Dict[str, str]] = None) -> urllib.request.OpenerDirector:
    handlers: List[Any] = [_NoRedirect()]
    if proxies is not None:
        handlers.append(urllib.request.ProxyHandler(proxies))
    return urllib.request.build_opener(*handlers)


def _why_not(e: BaseException, timeout: float) -> str:
    reason = getattr(e, "reason", e)
    if isinstance(reason, (socket.timeout, TimeoutError)) or isinstance(e, (socket.timeout, TimeoutError)):
        return f"The server did not answer within {int(timeout)} seconds."
    if isinstance(reason, ssl.SSLCertVerificationError):
        return "The secure connection failed: the server's certificate is not trusted by this computer."
    if isinstance(reason, ssl.SSLError):
        return "The secure connection failed (TLS error). Check that the address is the server's https:// address."
    if isinstance(reason, ConnectionRefusedError):
        return "Nothing answered at that address. Check that the model server is running and that the address and port are right."
    if isinstance(reason, socket.gaierror):
        return "That server name could not be found. Check the address."
    return "The server could not be reached. Check the address and your network connection."


#: After "The server asks for a key (HTTP 401)." when no key was sent and the caller does not say where one can be given (ModelEgress.key_help does).
ADD_KEY = "Add the key."


def probe_chat(url: str, model: str, key: str, *, timeout: float = 20.0, no_key_words: str = ADD_KEY) -> Dict[str, Any]:
    """One minimal ``/v1/chat/completions`` request. Plain words for each outcome; the reply text itself is never returned."""
    base = normalize_base(url)
    body: Dict[str, Any] = {"messages": [{"role": "user", "content": "Reply with the single word: ready"}], "max_tokens": 16, "temperature": 0,
                            "stream": False}
    if model:
        body["model"] = model
    # the same reading of a refusal as Sidekick's (agentic_os/sidekick_assistant.py): a model that accepts only its own temperature is asked
    # once more without one, as Sidekick does, and a key refused with a 400 is named as a key problem
    from agentic_os.sidekick_assistant import _BAD_KEY, _BAD_TEMPERATURE, _error_text
    t0 = time.monotonic()
    status: Optional[int] = None
    said = ""
    while True:
        req = urllib.request.Request(base + "/v1/chat/completions", data=json.dumps(body).encode("utf-8"), method="POST",
                                     headers={"Content-Type": "application/json", "Accept": "application/json"})
        if key:
            req.add_header("Authorization", f"Bearer {key}")
        try:
            with _opener().open(req, timeout=timeout) as resp:
                status = resp.status
                raw = resp.read(_READ_CAP + 1)
            break
        except urllib.error.HTTPError as e:
            said = _error_text(e) if e.code in (400, 422) else ""
            if "temperature" in body and _BAD_TEMPERATURE.search(said) and not _BAD_KEY.search(said):
                del body["temperature"]
                continue
            err = e
            break
        except (urllib.error.URLError, OSError, ValueError) as e:
            return {"ok": False, "words": _why_not(e, timeout), "status": None, "ms": int((time.monotonic() - t0) * 1000)}
    if status is None:
        e = err
        ms = int((time.monotonic() - t0) * 1000)
        if 300 <= e.code < 400:
            words = f"The server sent the request elsewhere (HTTP {e.code}); that was not followed. Use the address it serves the API at."
        elif e.code in (401, 403) or (e.code == 400 and _BAD_KEY.search(said)):
            words = (f"The server refused the key (HTTP {e.code}). Check the key." if key else f"The server asks for a key (HTTP {e.code}). {no_key_words or ADD_KEY}")
        elif e.code == 404:
            words = "The server has no such model, or no OpenAI-compatible chat endpoint at this address (HTTP 404). Check the model name and the address."
        elif e.code == 429:
            words = "The server is busy or the key's quota is used up (HTTP 429). Try again later."
        else:
            words = f"The server answered with an error (HTTP {e.code})."
        return {"ok": False, "words": words, "status": e.code, "ms": ms}
    ms = int((time.monotonic() - t0) * 1000)
    answered: Optional[bool]
    try:
        if len(raw) > _READ_CAP:
            raise ValueError
        doc = json.loads(raw.decode("utf-8"))
        msg = ((doc.get("choices") or [None])[0] or {}).get("message") or {}
        content = msg.get("content")
        # a reasoning model may still be thinking when the 16 tokens run out: its thinking is its answer so far. Servers name it
        # "reasoning_content" or, as vLLM does since its reasoning parsers were renamed, "reasoning" (Muse-Glimmer-1.5-30B on vLLM 0.36)
        answered = (isinstance(content, str) and bool(content.strip())) or any(
            isinstance(msg.get(k), str) and bool(msg[k].strip()) for k in ("reasoning_content", "reasoning"))
    except (ValueError, UnicodeDecodeError, AttributeError, IndexError, TypeError):
        answered = None
    if answered is None:
        return {"ok": False, "words": "Something answered, but not like an OpenAI-compatible model server.", "status": status, "ms": ms}
    if not answered:
        return {"ok": False, "words": "The server answered, but the model gave no text.", "status": status, "ms": ms}
    return {"ok": True, "words": f"The model answered ({ms} ms).", "status": status, "ms": ms}


def _models_of(raw: bytes, *, strict: bool = False) -> Optional[List[str]]:
    """The model ids of a ``/v1/models`` answer. ``strict`` (detection, where nobody typed the address): only the OpenAI list shape counts,
    ``{"object": "list", "data": [{"id": ..., "object": "model"}, ...]}``, and only the entries marked ``"object": "model"``; any other JSON with
    ``data[].id`` (a web app on a common port) is not a model server."""
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    data = doc.get("data") if isinstance(doc, dict) else None
    if not isinstance(data, list):
        return None
    if strict:
        if doc.get("object") != "list":
            return None
        data = [m for m in data if isinstance(m, dict) and m.get("object") == "model"]        # only entries that say they are models count
    out: List[str] = []
    for m in data:
        mid = m.get("id") if isinstance(m, dict) else None
        if isinstance(mid, str) and _MODEL_ID.match(mid) and mid not in out:
            out.append(mid)
        if len(out) >= _MAX_MODELS:
            break
    return out


def list_models(url: str, key: str = "", *, timeout: float = 10.0, no_key_words: str = ADD_KEY) -> Dict[str, Any]:
    """``GET <base>/v1/models`` once: ``{"ok", "models", "words"}``. No redirect is followed (a key must not travel elsewhere); a loopback address is
    asked directly, never through a proxy. Nothing the server says is shown back except the model ids, checked one by one."""
    base = normalize_base(url)
    req = urllib.request.Request(base + "/v1/models", headers={"Accept": "application/json"})
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    host = urlparse(base).hostname or ""
    try:
        direct = ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        direct = host == "localhost"
    try:
        with _opener(proxies={} if direct else None).open(req, timeout=timeout) as resp:
            raw = resp.read(_READ_CAP + 1)
    except urllib.error.HTTPError as e:
        if 300 <= e.code < 400:
            words = f"The server sent the request elsewhere (HTTP {e.code}); that was not followed. Use the address it serves the API at."
        elif e.code in (401, 403):
            words = (f"The server refused the key (HTTP {e.code}). Check the key." if key else f"The server asks for a key (HTTP {e.code}). {no_key_words or ADD_KEY}")
        elif e.code == 404:
            words = "No OpenAI-compatible model list at this address (HTTP 404). Check the address, or type the model name."
        else:
            words = f"The server answered with an error (HTTP {e.code}). Type the model name instead."
        return {"ok": False, "models": [], "words": words}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"ok": False, "models": [], "words": _why_not(e, timeout)}
    models = _models_of(raw) if len(raw) <= _READ_CAP else None
    if models is None:
        return {"ok": False, "models": [], "words": "Something answered, but not with an OpenAI-compatible model list. Type the model name instead."}
    if not models:
        return {"ok": True, "models": [], "words": "The server answered, but it lists no model. Load a model in it, or type the model name."}
    return {"ok": True, "models": models, "words": f"The server lists {len(models)} model{'s' if len(models) != 1 else ''}."}


def _probe_local(name: str, base: str, timeout: float) -> Dict[str, Any]:
    req = urllib.request.Request(base + "/v1/models", headers={"Accept": "application/json"})
    try:
        with _opener(proxies={}).open(req, timeout=timeout) as resp:      # loopback: never through a proxy
            raw = resp.read(_READ_CAP + 1)
    except (urllib.error.URLError, OSError, ValueError):
        return {"server": name, "url": base, "answered": False, "models": []}
    models = _models_of(raw, strict=True) if len(raw) <= _READ_CAP else None
    return {"server": name, "url": base, "answered": True, "models": models or []}


def local_servers() -> Tuple[Tuple[str, str], ...]:
    """The defaults, or what ``AGENTIC_OS_LOCAL_MODEL_SERVERS`` names instead (at most 8, loopback only, checked again when probed)."""
    raw = os.environ.get(LOCAL_SERVERS_ENV, "").strip()
    if not raw:
        return LOCAL_SERVERS
    out: List[Tuple[str, str]] = []
    for part in raw.split(";")[:8]:
        name, sep, base = part.partition("=")
        name, base = name.strip()[:40], base.strip()
        if sep and name and base.startswith("http://"):
            out.append((name, base))
    return tuple(out)


def detect_local(servers: Optional[Iterable[Tuple[str, str]]] = None, *, timeout: float = _LOCAL_WAIT) -> Dict[str, Any]:
    """Look for an OpenAI-compatible model server on this computer (the common ports of :data:`LOCAL_SERVERS` by default): ``GET <base>/v1/models`` on
    loopback addresses only, no key, no proxy, no redirect, each bounded by ``timeout``. A server is FOUND only when it answers with a model list
    in the OpenAI list shape holding at least one model; an open port, an error page or another service's JSON is not a model server. Each found server
    carries its address in ``words`` for the person to confirm before choosing it.
    ``{"found": [{server, url, models}], "checked": [{server, url, answered}]}``."""
    import concurrent.futures
    todo = []
    for name, base in (local_servers() if servers is None else servers):
        try:
            if not ipaddress.ip_address(urlparse(base).hostname or "").is_loopback:
                continue
        except ValueError:
            continue
        todo.append((str(name), normalize_base(base)))
    if not todo:
        return {"found": [], "checked": []}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(todo)) as ex:
        results = list(ex.map(lambda t: _probe_local(t[0], t[1], timeout), todo))
    seen: set = set()
    found = []
    for r in results:
        if r["answered"] and r["models"] and r["url"] not in seen:            # the same address named twice is found once
            seen.add(r["url"])
            found.append({"server": r["server"], "url": r["url"], "models": r["models"],
                          "words": f"A model server answers at {r['url']}. Use it only if you know what runs there: nothing is sent until you choose it."})
    return {"found": found, "checked": [{"server": r["server"], "url": r["url"], "answered": r["answered"]} for r in results]}


def default_dir() -> str:
    from agentic_os.user_context.store import default_dir as _d
    return _d()


__all__ = ["ModelEgress", "Authorization", "Decision", "NEEDS_CONSENT", "CONFIRM_AGAIN", "KEY_NOT_REMOVED", "CATEGORIES", "CATEGORY_WORDS", "CLASSIFICATION", "LOCAL_SERVERS", "ROLES", "ROLE_CATEGORIES",
           "ROLE_WORDS", "credential_name", "default_dir", "detect_local", "list_models", "plain_http_allowed", "probe_chat"]
