"""``redevops-sidecar model``: the launcher's Model view sets up the model that answers Sidekick.

The launcher starts this command once per action and writes ONE JSON request line on its stdin; nothing travels on the command line, so neither a model's
API key nor the credential store's master key is ever in argv, the environment, a file or a log. The answer is one JSON object on stdout.

Request (one line, at most :data:`MAX_REQUEST` bytes)::

    {"credentials_key": "<base64url>",            # the credential store's key from the operating system's secret store (agentic_os/desktop_credentials.py)
     "credentials_store": "macos-keychain" | "windows-credential-manager" | "secret-service" | "key-file",     # optional: which one
     "op": "status" | "detect" | "models" | "authorize" | "test" | "revoke",   (authorize tests first; "save_anyway": true keeps a failing one)
     ...the op's fields}

    status      -> {"ok": true, "credentials": {"available", "store", "words"}, "serving": id or null, "selected": id or null,
                    "answering": id or null, "selected_problem", "selected_words", "selected_remedy", "endpoints": [{..., "selected", "key",
                    "usable", "problem", "problem_words"}], "categories": {...}, "roles": {...}}   (ModelEgress.model_status)
    detect      -> {"ok": true, "found": [{server, url, models, authorized}], "checked": [{server, url, answered}]}
    models      {url, key?: str, allow_external?: bool} or {id} -> {"ok": bool, "models": [...], "words": "..."}   (the key is used for this one request,
                not kept; an outside address only with allow_external, the person's confirmation)
    authorize   {url, model, categories: [...], key?: str, keep_key?: bool, forget_key?: bool, allow_external?: bool, roles?: [...]}
                (a key already kept for the same address and model is kept unless a new key replaces it or forget_key removes it)
                -> {"ok": true, "authorization": {...}, + status}  or  {"ok": false, "error": code, "words": "..."}
    test        {id} -> {"ok": true, "test": {"ok", "words", "status", "ms"}, + status}
    revoke      {id} -> {"ok": true, "revoked": bool, + status}

Every rule is the one the browser's "Where your words may go" screen goes through (agentic_os/model_egress.py): per-category authorization, the trust
boundary checked, an outside address only with ``allow_external``, a kept key only over https outside this computer and its private network. An endpoint
says only whether a key is kept (``key_stored``); no key is ever printed. Exit status 0 for every answered request (a refusal included), 2 for a request
that is not one.
"""
from __future__ import annotations

import json
import sys
from typing import Any, Callable, Dict, Optional

from agentic_os import desktop_credentials
from agentic_os.model_egress import CATEGORIES, CATEGORY_WORDS, ROLE_WORDS, ModelEgress, detect_local
from agentic_os.user_context.model import ContextError

MAX_REQUEST = 64 * 1024
OPS = ("status", "detect", "models", "authorize", "test", "revoke")
ACTOR = "person (launcher)"


def _egress() -> ModelEgress:
    from agentic_os.user_context import store as _ucs
    # a change made here still rewrites the suite's generated environment: installation_config.on_models_changed finds the recorded copies
    # through the installation's default state directory (no watched config is needed in this short-lived process; review R3-6)
    return ModelEgress(_ucs.from_env().dir)


def _status(egress: ModelEgress) -> Dict[str, Any]:
    # the same status as Settings › Models (B8-01, ModelEgress.model_status): "serving" is the selected endpoint; whether it can answer now is
    # "answering" and the endpoint's "usable"/"key"/"problem"
    status = egress.model_status("sidekick")
    return {"ok": True, "credentials": egress.credentials_state(), **egress.status_fields(status), "endpoints": egress.endpoint_views(status),
            "state": egress.state(), "categories": {c: CATEGORY_WORDS[c] for c in CATEGORIES}, "roles": dict(ROLE_WORDS)}


def handle(req: Dict[str, Any], *, egress: Optional[ModelEgress] = None, credentials: Optional[desktop_credentials.DesktopCredentials] = None,
           detect: Callable[[], Dict[str, Any]] = detect_local) -> Dict[str, Any]:
    """Answer one request (already parsed)."""
    creds = desktop_credentials.CREDENTIALS if credentials is None else credentials
    creds.expect_launcher()                                          # only the launcher runs this command
    key = desktop_credentials.decode_key(req.get("credentials_key"))
    if key is not None:
        creds.open(key, desktop_credentials.store_kind(req.get(desktop_credentials.STORE_FIELD)))
    eg = egress if egress is not None else _egress()
    if credentials is not None and eg._credentials is None:          # noqa: SLF001 - a test injects its own store
        eg._credentials = credentials                                  # noqa: SLF001
    eg.env_field = False                                             # the launcher's Model view has a key field, never a variable's name
    op = req.get("op")
    try:
        if op == "status":
            return _status(eg)
        if op == "detect":
            found = detect()
            authorized = {(a.url, a.model) for a in eg.list()}
            for f in found.get("found", []):
                f["authorized"] = [m for m in f.get("models", []) if (f.get("url"), m) in authorized]
            return {"ok": True, **found}
        if op == "models":
            listed = eg.list_models(url=req.get("url"), key=req.get("key"), auth_id=str(req.get("id") or ""), allow_external=req.get("allow_external") is True)
            return {**listed, "ok": bool(listed.get("ok"))}
        if op == "authorize":
            cats, roles = req.get("categories"), req.get("roles")
            checked = None
            if req.get("save_anyway") is not True:
                # Save tests first: a failing endpoint is kept only when the person chooses "save anyway"
                checked = eg.check_before_save(req.get("url"), model=str(req.get("model") or ""), key=req.get("key"), keep_key=req.get("keep_key") is True,
                                               allow_external=req.get("allow_external") is True, forget_key=req.get("forget_key") is True)
                if not checked["ok"]:
                    return {"ok": False, "error": "test_failed", "words": checked["words"], "check": checked}
            a = eg.authorize(req.get("url"), categories=cats if isinstance(cats, list) else [], model=str(req.get("model") or ""),
                             allow_external=req.get("allow_external") is True, key=req.get("key"), keep_key=req.get("keep_key") is True,
                             forget_key=req.get("forget_key") is True, note=str(req.get("note") or ""), actor=ACTOR, roles=roles if isinstance(roles, list) else ())
            return {**_status(eg), "authorization": a.public(), "check": checked}
        if op == "test":
            tested = eg.test(str(req.get("id") or ""), actor=ACTOR)
            return {**_status(eg), "test": tested}
        if op == "revoke":
            revoked = eg.revoke(str(req.get("id") or ""), actor=ACTOR)
            return {**_status(eg), "revoked": revoked}                       # the list as it is after the change
    except ContextError as e:
        return {"ok": False, "error": e.code, "words": e.message}
    except desktop_credentials.CredentialsUnavailable as e:
        return {"ok": False, "error": "credentials_unavailable", "words": str(e)}
    return {"ok": False, "error": "bad_request", "words": "Not a model request."}


def parse_request(raw: bytes) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_REQUEST:
        return None
    try:
        obj = json.loads(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(obj, dict) or obj.get("op") not in OPS:
        return None
    return obj


def cli(argv, *, stdin=None, out=None) -> int:
    """The ``model`` command: no arguments, one JSON request on stdin, one JSON answer on stdout."""
    out = out or sys.stdout
    if argv:
        out.write(json.dumps({"ok": False, "error": "bad_request", "words": "The model command takes its request on standard input only."}) + "\n")
        return 2
    src = stdin if stdin is not None else sys.stdin.buffer
    raw = src.readline(MAX_REQUEST + 1)              # one line: the launcher keeps the pipe open (its tether) until the answer is read
    req = parse_request(raw.strip())
    if req is None:
        out.write(json.dumps({"ok": False, "error": "bad_request", "words": "Not a model request."}) + "\n")
        return 2
    res = handle(req)
    out.write(json.dumps(res) + "\n")
    out.flush()
    return 0


__all__ = ["cli", "handle", "parse_request", "MAX_REQUEST", "OPS"]
