"""The configuration of one installation, in one place: the models a person allowed, the apps they connected and the suite services it links to.

``aos.installation-config/v1`` is a VIEW over three files that keep their own schemas (nothing is moved or rewritten):

    models            ``<context dir>/model-egress.json``     (``aos.model-egress/v1``, agentic_os/model_egress.py)
    connections       ``<state dir>/app-connections.json``    (``aos.app-connections/v1``, agentic_os/app_connections.py)
    linked services   ``<state dir>/linked-services.json``    (``aos.linked-services/v1``, this module): the addresses of the suite's
                      services (a console, suite servers, business apps) and where the suite's generated model environment is written

No key is in any of them. Keys live only in the credential store (agentic_os/desktop_credentials.py: every desktop build) and are read
at the moment of use.

Readers outside this process (the suite's services, context-runtime, agents) get the model through a GENERATED ENVIRONMENT FILE:
:meth:`InstallationConfig.write_suite_env` writes ``model.env`` (0600, all-or-nothing) with the canonical names of agentic_os/llm_env.py
and every alias, from the endpoint the ``apps`` role uses (agentic_os/model_egress.py ``for_role``). Once a path is recorded, every
authorization or revocation rewrites it (:func:`watch`). Compose reads it with ``env_file: [{path: model.env, required: false}]``; a
service picks a change up when it is restarted. An endpoint OUTSIDE the person's network is written only when they authorized it for their
apps' records (``app_state``), and then named in ``REDEVOPS_LLM_ALLOW_EXTERNAL``; with no such endpoint the file says so by leaving the
address empty, and the services run without a model. There is no runtime-configuration HTTP endpoint: each service would need its own
credential for it, and a restart is enough for a setting that changes rarely.

The suite's connection manifest (workstream A's bootstrap; provisional schema ``aos.suite-manifest/v1``) is imported by
:meth:`InstallationConfig.import_manifest`: every service becomes a linked service, and a service that carries credentials is connected
through :meth:`agentic_os.app_connections.AppConnections.connect` (checked with the app itself, kept only if the app accepted it).
"""
from __future__ import annotations

import json
import os
import re
import stat
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

from agentic_os import llm_env
from agentic_os._platform import files
from agentic_os.model_egress import ROLES, ModelEgress, plain_http_allowed
from agentic_os.user_context.model import ContextError

SCHEMA = "aos.installation-config/v1"
LINKED_SCHEMA = "aos.linked-services/v1"
LINKED_FILE = "linked-services.json"
MANIFEST_SCHEMA = "aos.suite-manifest/v1"
SUITE_ENV_FILE = "model.env"
MAX_LINKED = 64
MAX_MANIFEST = 1024 * 1024
_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
_SAFE_VALUE = re.compile(r"^[A-Za-z0-9._:/@%+=,~-]*$")
_SOURCES = ("person", "launcher", "manifest")


@dataclass(frozen=True)
class ResolvedModel:
    """The model a role uses now: where, which, and the key read at this moment (``""``: none needed). Never logged or shown."""
    endpoint_id: str
    base_url: str
    model: str
    boundary: str
    api_key: str
    app_state_allowed: bool

    def public(self) -> Dict[str, Any]:
        return {"endpoint": self.endpoint_id, "url": self.base_url, "model": self.model, "boundary": self.boundary, "key": bool(self.api_key)}


def _clean_service_url(raw: Any) -> str:
    u = str(raw or "").strip()
    p = urlparse(u)
    if (p.scheme not in ("http", "https") or not p.hostname or p.username or p.password or p.query or p.fragment or len(u) > 300
            or any(ord(c) < 0x21 for c in u)):
        raise ContextError("bad_url", "Give the service's address, like http://127.0.0.1:8080 (no password, query or fragment in it).")
    if p.scheme == "http" and not plain_http_allowed(p.hostname):
        raise ContextError("https_required", "Plain http:// is accepted only for this computer and its private network. Use the https:// address.")
    return u.rstrip("/")


def _env_line(name: str, value: str) -> str:
    if "\n" in value or "\r" in value or "\x00" in value:
        raise ContextError("bad_value", f"{name} cannot be written to an environment file (it has a line break).")
    if _SAFE_VALUE.match(value):
        return f"{name}={value}"
    if "'" in value:
        raise ContextError("bad_value", f"{name} cannot be written to an environment file (it has a quote).")
    return f"{name}='{value}'"


class InstallationConfig:
    """One installation's configuration. ``connections`` may be None (a process that has no app connections, for example the ``model``
    command); ``state_dir`` is where ``linked-services.json`` lives."""

    def __init__(self, *, egress: ModelEgress, state_dir: str, connections: Any = None, clock: Callable[[], float] = time.time):
        self.egress, self.connections, self.state_dir, self._clock = egress, connections, state_dir, clock
        self._path = os.path.join(state_dir, LINKED_FILE)
        self._lock = threading.RLock()

    # ── linked services ───────────────────────────────────────────────────────────────────────────────────────────
    def _read(self) -> Dict[str, Any]:
        empty: Dict[str, Any] = {"schema": LINKED_SCHEMA, "services": [], "suite_env": {}}
        try:
            doc = json.loads(files.read_regular(self._path).decode("utf-8"))
        except FileNotFoundError:
            return empty
        except (OSError, ValueError, UnicodeDecodeError):
            return {**empty, "unreadable": True}
        if not isinstance(doc, dict) or doc.get("schema") != LINKED_SCHEMA:
            return {**empty, "unreadable": True}
        services = []
        for s in doc.get("services") or []:
            if isinstance(s, dict) and isinstance(s.get("id"), str) and _ID.match(s["id"]) and isinstance(s.get("url"), str):
                services.append({"id": s["id"], "label": str(s.get("label") or s["id"])[:120], "url": s["url"][:300],
                                 "source": s.get("source") if s.get("source") in _SOURCES else "person", "kind": str(s.get("kind") or "")[:40]})
        env = doc.get("suite_env") if isinstance(doc.get("suite_env"), dict) else {}
        return {"schema": LINKED_SCHEMA, "services": services[:MAX_LINKED],
                "suite_env": {"path": str(env.get("path") or ""), "written_at": env.get("written_at")} if env.get("path") else {}}

    def _write(self, doc: Dict[str, Any]) -> None:
        files.ensure_private_dir(self.state_dir)
        files.atomic_write(self._path, json.dumps(doc, indent=1, sort_keys=True).encode("utf-8"))

    def linked_services(self) -> List[Dict[str, Any]]:
        return self._read()["services"]

    def link(self, service_id: Any, url: Any, *, label: Any = "", source: str = "person", kind: str = "") -> Dict[str, Any]:
        sid = str(service_id or "")
        if not _ID.match(sid):
            raise ContextError("bad_id", "A service id is lower-case letters, digits, '.', '_' and '-' (at most 63).")
        clean = _clean_service_url(url)
        with self._lock:
            doc = self._read()
            if doc.get("unreadable"):
                raise ContextError("store_unavailable", "The linked services file cannot be read; nothing was changed.")
            rows = [s for s in doc["services"] if s["id"] != sid]
            if len(rows) >= MAX_LINKED:
                raise ContextError("too_many", f"At most {MAX_LINKED} linked services.")
            row = {"id": sid, "label": str(label or sid).strip()[:120] or sid, "url": clean, "source": source if source in _SOURCES else "person",
                   "kind": str(kind or "")[:40]}
            self._write({"schema": LINKED_SCHEMA, "services": rows + [row], "suite_env": doc["suite_env"]})
        return row

    def unlink(self, service_id: Any) -> bool:
        with self._lock:
            doc = self._read()
            rows = [s for s in doc["services"] if s["id"] != service_id]
            if doc.get("unreadable") or len(rows) == len(doc["services"]):
                return False
            self._write({"schema": LINKED_SCHEMA, "services": rows, "suite_env": doc["suite_env"]})
        return True

    # ── the model each role uses ──────────────────────────────────────────────────────────────────────────────────
    def model_for(self, role: str) -> Optional[ResolvedModel]:
        """The endpoint ``role`` uses with its key read now, or None (nothing authorized for it, or its kept key cannot be read)."""
        d = self.egress.for_role(role)
        a = d.authorization if d.permitted else None
        if a is None:
            return None
        key = self.egress.key_for(a)
        if key is None:
            return None
        return ResolvedModel(a.id, a.url, a.model, a.boundary, key, "app_state" in a.categories)

    def suite_environment(self) -> Dict[str, str]:
        """The generated environment of the suite: the ``apps`` endpoint, or empty values when there is none (the services then run without a
        model, as they do today). An outside endpoint only with the person's explicit authorization for their apps' records."""
        m = self.model_for("apps")
        if m is None or not m.app_state_allowed:
            return llm_env.suite_environment(base_url="", model="", api_key="")
        return llm_env.suite_environment(base_url=m.base_url, model=m.model, api_key=m.api_key, allow_external=m.boundary == "outside")

    def write_suite_env(self, path: Any = None) -> Dict[str, Any]:
        """Write the generated environment to ``path`` (or the path recorded before) and record it. ``path`` must be absolute, end in ``.env``
        and be in a directory that exists and that only this user can write."""
        with self._lock:
            doc = self._read()
            target = str(path or (doc.get("suite_env") or {}).get("path") or "")
            if not target:
                raise ContextError("no_path", "Say where the suite's environment file goes (an absolute path ending in .env).")
            if not os.path.isabs(target) or not target.endswith(".env") or "\x00" in target or len(target) > 1024:
                raise ContextError("bad_path", "The environment file must be an absolute path ending in .env.")
            folder = os.path.dirname(target)
            try:
                st = os.stat(folder)
            except OSError:
                raise ContextError("bad_path", "The folder of the environment file does not exist.") from None
            if not stat.S_ISDIR(st.st_mode):
                raise ContextError("bad_path", "The folder of the environment file is not a folder.")
            if files.HAS_POSIX_MODES and (st.st_mode & (stat.S_IWGRP | stat.S_IWOTH) or st.st_uid != os.getuid()):
                raise ContextError("bad_path", "The folder of the environment file can be written by someone else; choose a private folder.")
            if os.path.islink(target):
                raise ContextError("bad_path", "The environment file is a link; remove it first.")
            values = self.suite_environment()
            lines = ["# Generated by the desktop app from the model you allowed for your apps (Settings > Models). Do not edit:",
                     "# it is rewritten when that choice changes. Restart the suite's services to use a change."]
            lines += [_env_line(k, v) for k, v in values.items()]
            files.atomic_write(target, ("\n".join(lines) + "\n").encode("utf-8"))
            now = round(self._clock(), 3)
            if not doc.get("unreadable"):
                self._write({"schema": LINKED_SCHEMA, "services": doc["services"], "suite_env": {"path": target, "written_at": now}})
        configured = bool(values.get(llm_env.BASE_URL))
        return {"path": target, "written_at": now, "model": configured,
                "words": ("The suite's services will use the model you allowed for your apps after they restart." if configured else
                          "No model is allowed for your apps yet, so the suite's services run without one. Allow one in Settings > Models "
                          "(tick records and figures from your applications).")}

    def refresh_suite_env(self) -> Optional[Dict[str, Any]]:
        """Rewrite the recorded environment file, if one is recorded (after a change of the models)."""
        if not (self._read().get("suite_env") or {}).get("path"):
            return None
        return self.write_suite_env()

    # ── the suite's connection manifest (workstream A) ────────────────────────────────────────────────────────────
    def import_manifest(self, path: Any) -> Dict[str, Any]:
        """Link every service of the manifest at ``path`` and connect the ones that carry credentials (checked with the app; kept only if it
        accepted them). The manifest must be a regular file of this user that nobody else can write."""
        p = str(path or "")
        if not os.path.isabs(p):
            raise ContextError("bad_path", "Give the absolute path of the suite's connection manifest.")
        try:
            st = os.lstat(p)
        except OSError:
            raise ContextError("not_found", "There is no file at that path.") from None
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_MANIFEST:
            raise ContextError("bad_manifest", "That is not a connection manifest (not a regular file, or too large).")
        if files.HAS_POSIX_MODES and (st.st_mode & (stat.S_IWGRP | stat.S_IWOTH) or st.st_uid != os.getuid()):
            raise ContextError("bad_manifest", "The manifest can be changed by someone else, so it is not used. Make it private to your user (chmod 600).")
        try:
            doc = json.loads(files.read_regular(p).decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            raise ContextError("bad_manifest", "The manifest is not readable JSON.") from None
        if not isinstance(doc, dict) or doc.get("schema") != MANIFEST_SCHEMA or not isinstance(doc.get("services"), list):
            raise ContextError("bad_manifest", f"That is not a suite connection manifest ({MANIFEST_SCHEMA}).")
        linked, connected, refused = [], [], []
        for s in doc["services"][:MAX_LINKED]:
            if not isinstance(s, dict):
                continue
            sid, label = str(s.get("id") or ""), str(s.get("label") or s.get("id") or "")
            try:
                self.link(sid, s.get("url"), label=label, source="manifest", kind=str(s.get("kind") or ""))
                linked.append(sid)
            except ContextError as e:
                refused.append({"id": sid[:63], "words": e.message})
                continue
            conn = s.get("connection")
            if isinstance(conn, dict) and self.connections is not None:
                provider, fields = str(conn.get("provider") or ""), conn.get("fields")
                try:
                    out = self.connections.connect(provider, fields if isinstance(fields, dict) else {})
                except Exception as e:  # noqa: BLE001 - ConnectionsError and the like: plain words, never a value
                    out = {"provider": provider, "connected": False, "detail": getattr(e, "text", "") or "The app could not be connected."}
                connected.append({"provider": provider[:64], "connected": out.get("verified") is True, "detail": str(out.get("detail") or "")[:300]})
        env_dir = doc.get("env_dir")
        env = None
        if isinstance(env_dir, str) and os.path.isabs(env_dir) and os.path.isdir(env_dir):
            try:
                env = self.write_suite_env(os.path.join(env_dir, SUITE_ENV_FILE))
            except ContextError as e:
                refused.append({"id": "env_dir", "words": e.message})
        return {"linked": linked, "connections": connected, "refused": refused, "suite_env": env}

    # ── one answer for the screens ────────────────────────────────────────────────────────────────────────────────
    def status(self) -> Dict[str, Any]:
        eg = self.egress
        d = eg.decide({"question"})
        serving = d.authorization.id if d.permitted and d.authorization else None
        roles = {}
        for r in ROLES:
            rd = eg.for_role(r)
            roles[r] = rd.authorization.id if rd.permitted and rd.authorization else None
        endpoints = [{**a.public(), "serves_questions": a.id == serving} for a in eg.list()]
        conns: List[Dict[str, Any]] = []
        if self.connections is not None:
            for row in self.connections.business_rows() + [r for r in self.connections.catalogue_rows() if r.get("state") == "VERIFIED_READ"]:
                rec = self.connections.record(row.get("provider", "")) or {}
                conns.append({k: row.get(k) for k in ("provider", "display_name", "kind", "state", "health", "verified", "account", "what_it_does",
                                                      "credential_fields")} | {"connected": row.get("state") == "VERIFIED_READ",
                                                                              "address": str(rec.get("address") or "")})
        doc = self._read()
        return {"ok": True, "schema": SCHEMA, "credentials": eg.credentials_state(),
                "models": {"state": eg.state(), "endpoints": endpoints, "serving": serving, "roles": roles},
                "connections": conns, "linked_services": doc["services"], "suite_env": doc.get("suite_env") or {},
                # a model address configured in this process's environment (the names only): it sends nothing unless authorized above
                "environment": [n for n in (llm_env.BASE_URL,) + llm_env.BASE_URL_ALIASES if (os.environ.get(n) or "").strip()]}


# ── what Summary / Your stack say (audit TF-1, the server side) ─────────────────────────────────────────────────────
def runtime_models(egress: ModelEgress) -> List[Dict[str, Any]]:
    """The models of this installation as "Your stack" lists them: every authorized endpoint, the one that answers questions first and
    "In use", the others "Allowed, not in use". Never a key."""
    d = egress.decide({"question"})
    serving = d.authorization.id if d.permitted and d.authorization else None
    rows = []
    for a in sorted(egress.list(), key=lambda x: (x.id != serving, -x.authorized_at)):
        name = a.model or a.url
        rows.append({"name": name, "role": "primary" if a.id == serving else "fallback", "state": "ok" if a.id == serving else "mut",
                     "detail": "In use" if a.id == serving else "Allowed, not in use", "url": a.url, "boundary": a.boundary, "roles": list(a.roles)})
    return rows


def connected_apps(connections: Any) -> List[Dict[str, Any]]:
    """The apps a person connected here (checked with the app; a failed or unreadable check says so), as the overview lists them."""
    if connections is None:
        return []
    out = []
    for row in connections.business_rows() + connections.catalogue_rows():
        if row.get("state") == "VERIFIED_READ" and row.get("provider") not in {o["provider"] for o in out}:
            out.append(row)
    return out


def default_state_dir(env: Optional[Dict[str, str]] = None) -> str:
    from agentic_os.desktop_profile import state_dir
    return state_dir(env)


def for_desktop(*, connections: Any = None, egress: Optional[ModelEgress] = None) -> InstallationConfig:
    """The installation's configuration as the desktop sidecar sees it (the per-user directories of agentic_os/user_context and desktop_profile)."""
    if egress is None:
        from agentic_os.user_context import store as _ucs
        egress = ModelEgress(_ucs.from_env().dir)
    return InstallationConfig(egress=egress, state_dir=default_state_dir(), connections=connections)


_WATCHED: Dict[str, InstallationConfig] = {}


def watch(cfg: InstallationConfig) -> None:
    """Rewrite the recorded suite environment after every change of the models in this process."""
    key = os.path.abspath(cfg.state_dir)
    first = not _WATCHED
    _WATCHED[key] = cfg
    if first:
        def _changed(egress: ModelEgress) -> None:
            for c in list(_WATCHED.values()):
                if os.path.abspath(str(c.egress.dir)) == os.path.abspath(str(egress.dir)):
                    try:
                        c.refresh_suite_env()
                    except ContextError:
                        pass
        ModelEgress.on_change(_changed)


def model_from_store(role: str) -> Optional[ResolvedModel]:
    """For a reader in the desktop sidecar (governed apps, the mission planner): the model ``role`` uses, from the installation's own store, or
    None. Only when the installation has a model-egress file (an installed desktop app); a server without one is unaffected."""
    try:
        from agentic_os.user_context import store as _ucs
        from pathlib import Path
        directory = Path(_ucs.from_env().dir)
    except Exception:                                             # noqa: BLE001
        return None
    from agentic_os.model_egress import FILE
    if not (directory / FILE).exists():
        return None
    try:
        return InstallationConfig(egress=ModelEgress(directory), state_dir=default_state_dir()).model_for(role)
    except Exception:                                             # noqa: BLE001 - a reader degrades to "no model", never to another endpoint
        return None


__all__ = ["InstallationConfig", "ResolvedModel", "SCHEMA", "LINKED_SCHEMA", "MANIFEST_SCHEMA", "SUITE_ENV_FILE", "connected_apps", "for_desktop",
           "model_from_store", "runtime_models", "watch"]
