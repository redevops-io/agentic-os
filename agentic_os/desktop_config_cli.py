"""``redevops-sidecar config``: the launcher's Apps view reads and changes the installation's configuration.

Same shape as the ``model`` command (agentic_os/desktop_model_cli.py): the launcher starts this command once per action and writes ONE JSON
request line on its stdin; nothing travels on the command line, so neither an app's key nor the credential store's master key is ever in argv,
the environment, a file or a log. The answer is one JSON object on stdout.

Request (one line, at most :data:`MAX_REQUEST` bytes)::

    {"credentials_key": "<base64url>", "credentials_store": "...",      # as for `model` (agentic_os/desktop_credentials.py)
     "op": "status" | "link" | "unlink" | "connect" | "disconnect" | "check" | "import_manifest" | "suite_env" | "suite_env_forget",
     ...the op's fields}

    status           -> {"ok": true, "schema": "aos.installation-config/v1", "credentials", "models", "connections", "linked_services", "suite_env"}
    link             {id, url, label?}           -> status
    unlink           {id}                        -> status + {"unlinked": bool}
    connect          {provider, fields: {...}}   -> status + {"outcome": {provider, state, connected, verified, account_ref, detail}}
    disconnect       {provider}                  -> status + {"outcome": ...}
    check            {provider}                  -> status + {"outcome": ...}
    import_manifest  {path} | {manifest, keys?}, allow_hosts?  -> status + {"imported": {linked, connections, refused, suite_env}}
                     (manifest/keys: the texts of connection-manifest.json and keys.env the person chose in the launcher)
    suite_env        {path?}                     -> status + {"written": {path, written_at, model, words}}
    suite_env_forget {drop_paths?}               -> status + {"forgotten": {forgotten, removed, pending, dropped_pending, not_dropped, words}}  (stops the
                                                    rewrites, deletes the file; drop_paths: the waiting copies the person was shown and chose to stop
                                                    tracking; only those are dropped)

A refusal is ``{"ok": false, "error": code, "words": "..."}``. Every rule is the one the browser goes through (agentic_os/app_connections.py,
agentic_os/installation_config.py): a connection is checked with the app itself and kept only if it accepted it. No key is ever printed.
Exit status 0 for every answered request (a refusal included), 2 for a request that is not one.
"""
from __future__ import annotations

import json
import sys
from typing import Any, Dict, Optional

from agentic_os import desktop_credentials
from agentic_os.user_context.model import ContextError

MAX_REQUEST = 256 * 1024
OPS = ("status", "link", "unlink", "connect", "disconnect", "check", "import_manifest", "suite_env", "suite_env_forget")


def _config(connections: Any = None, config: Any = None):
    if config is not None:
        return config
    from agentic_os import installation_config
    if connections is None:
        from agentic_os.app_connections import build_desktop_connections
        connections = build_desktop_connections()
    cfg = installation_config.for_desktop(connections=connections)
    installation_config.watch(cfg)
    return cfg


def handle(req: Dict[str, Any], *, config: Any = None, credentials: Optional[desktop_credentials.DesktopCredentials] = None) -> Dict[str, Any]:
    """Answer one request (already parsed)."""
    creds = desktop_credentials.CREDENTIALS if credentials is None else credentials
    key = desktop_credentials.decode_key(req.get("credentials_key"))
    if key is not None:
        creds.open(key, desktop_credentials.store_kind(req.get(desktop_credentials.STORE_FIELD)))
    cfg = _config(config=config)
    op = req.get("op")
    try:
        if op == "status":
            return cfg.status()
        if op == "link":
            cfg.link(req.get("id"), req.get("url"), label=req.get("label") or "", source="launcher")
            return cfg.status()
        if op == "unlink":
            return {**cfg.status(), "unlinked": cfg.unlink(str(req.get("id") or ""))}
        if op in ("connect", "disconnect", "check"):
            from agentic_os.app_connections import ConnectionsError
            if cfg.connections is None:
                return {"ok": False, "error": "connections_off", "words": "App connections are not available here."}
            provider = str(req.get("provider") or "")
            try:
                if op == "connect":
                    fields = req.get("fields")
                    outcome = cfg.connections.connect(provider, fields if isinstance(fields, dict) else None)
                elif op == "disconnect":
                    outcome = cfg.connections.disconnect(provider)
                else:
                    outcome = cfg.connections.check(provider)
            except ConnectionsError as e:
                return {"ok": False, "error": "refused", "words": e.text}
            return {**cfg.status(), "outcome": outcome}
        if op == "import_manifest":
            if "manifest" in req:                                   # the files the person chose in the launcher (their contents)
                imported = cfg.import_manifest(text=req.get("manifest"), keys_text=req.get("keys"), allow_hosts=req.get("allow_hosts") or ())
            else:
                imported = cfg.import_manifest(req.get("path"), allow_hosts=req.get("allow_hosts") or ())
            return {**cfg.status(), "imported": imported}
        if op == "suite_env":
            written = cfg.write_suite_env(req.get("path") or None)
            return {**cfg.status(), "written": written}
        if op == "suite_env_forget":
            if req.get("drop_pending") is True and req.get("drop_paths") is None:
                return {"ok": False, "error": "drop_paths_required", "words": "Name the copies to stop tracking (drop_paths), as they were shown; "
                                                                             "nothing was changed."}
            forgotten = cfg.forget_suite_env(drop_paths=req.get("drop_paths"))
            return {**cfg.status(), "forgotten": forgotten}
    except ContextError as e:
        return {"ok": False, "error": e.code, "words": e.message}
    except desktop_credentials.CredentialsUnavailable as e:
        return {"ok": False, "error": "credentials_unavailable", "words": str(e)}
    except Exception as e:                                           # noqa: BLE001 - always one answer, never a traceback (review R3-3)
        return {"ok": False, "error": "failed", "words": f"The action could not be completed ({type(e).__name__}). Nothing was shown or sent."}
    return {"ok": False, "error": "bad_request", "words": "Not a configuration request."}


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
    """The ``config`` command: no arguments, one JSON request on stdin, one JSON answer on stdout."""
    out = out or sys.stdout
    if argv:
        out.write(json.dumps({"ok": False, "error": "bad_request", "words": "The config command takes its request on standard input only."}) + "\n")
        return 2
    src = stdin if stdin is not None else sys.stdin.buffer
    raw = src.readline(MAX_REQUEST + 1)
    req = parse_request(raw.strip())
    if req is None:
        out.write(json.dumps({"ok": False, "error": "bad_request", "words": "Not a configuration request."}) + "\n")
        return 2
    res = handle(req)
    out.write(json.dumps(res) + "\n")
    out.flush()
    return 0


__all__ = ["cli", "handle", "parse_request", "MAX_REQUEST", "OPS"]
