"""The user-context store: one private JSON file in the person's own data directory.

* Location: ``$AGENTIC_OS_USER_CONTEXT_DIR`` (absolute), else in a container image beside the authority database (with the server's other
  state, on its volume), else the per-user data directory of the platform (macOS ``~/Library/Application Support``,
  Windows ``%LOCALAPPDATA%``, elsewhere ``$XDG_DATA_HOME`` or ``~/.local/share``), under the app id, next to the registration audit.
* Private: the directory and file are 0700/0600 (a protected user-only ACL on Windows), written all-or-nothing (``files.atomic_write``), read without
  following a link, serialised across processes by a lock file. Permissions are the only protection at rest in this release; the documentation says so.
* Every read is of the file as it is now. There is no cache, so disabling or deleting an entry takes effect on the very next workflow.
* A file that cannot be read (corrupt, a newer schema, unreadable) leaves the app working with context switched off, the file preserved (a corrupt one is
  copied aside once), and every write refused until the person explicitly recovers. Nothing is guessed or silently repaired.
* Holds NO file authority: it remembers where a person's folders were (so the app can offer "register again") and nothing that grants access to them.
* The audit trail (``user-context-audit.jsonl``) records what happened to which entry (ids, kinds, scopes, counts), never the text.
"""
from __future__ import annotations

import json
import logging
import ntpath
import os
import posixpath
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from agentic_os._platform import files, locks

from .model import (MAX_ENTRIES, SCHEMA, SCHEMA_VERSION, ContextError, Entry, entry_from_stored, validate_entry)

APP_ID = "io.redevops.agentic-apps"
ENV_DIR = "AGENTIC_OS_USER_CONTEXT_DIR"
ENV_CONTAINER = "AGENTIC_OS_CONTAINER"          # "1" in the Projects container image, and nowhere else
FILE = "user-context.json"
AUDIT = "user-context-audit.jsonl"
MAX_LOCATIONS = 50


def default_dir(env: Optional[Mapping[str, str]] = None, home: Optional[str] = None, platform: Optional[str] = None) -> str:
    env = os.environ if env is None else env
    home = home if home is not None else os.path.expanduser("~")
    platform = sys.platform if platform is None else platform
    explicit = (env.get(ENV_DIR) or "").strip()
    if explicit and (posixpath.isabs(explicit) or ntpath.isabs(explicit)):
        return explicit
    if platform == "darwin":
        return posixpath.join(home, "Library", "Application Support", APP_ID, "context")
    if platform.startswith("win"):
        return ntpath.join(env.get("LOCALAPPDATA") or ntpath.join(home, "AppData", "Local"), APP_ID, "context")
    xdg = (env.get("XDG_DATA_HOME") or "").strip()
    return posixpath.join(xdg if xdg and posixpath.isabs(xdg) else posixpath.join(home, ".local", "share"), APP_ID, "context")


class UserContextStore:
    def __init__(self, directory: "str | os.PathLike[str]", *, clock=time.time):
        self.dir = Path(os.fspath(directory))
        self.path = self.dir / FILE
        self.audit_path = self.dir / AUDIT
        self._lock_path = self.dir / (FILE + ".lock")
        self._clock = clock

    # ── reading ───────────────────────────────────────────────────────────────────────────────────────────
    def _read(self) -> Tuple[Dict[str, Any], Dict[str, str]]:
        """(document, state). ``state`` is {"state": "empty"|"ok"|"corrupt"|"newer_version"|"unreadable", "detail": ...}."""
        if not self.path.exists():
            return {"schema": SCHEMA, "version": SCHEMA_VERSION, "revision": 0, "entries": [], "locations": []}, {"state": "empty", "detail": ""}
        try:
            raw = files.read_regular(self.path)
        except OSError as e:
            return self._blank(), {"state": "unreadable", "detail": type(e).__name__}
        try:
            doc = json.loads(raw.decode("utf-8"))
            if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or not isinstance(doc.get("entries"), list):
                raise ValueError("not a user-context file")
        except (ValueError, UnicodeDecodeError):
            return self._blank(), {"state": "corrupt", "detail": "the file is not a readable context file"}
        if int(doc.get("version") or 0) > SCHEMA_VERSION:
            return self._blank(), {"state": "newer_version", "detail": f"written by a newer app (schema {doc.get('version')})"}
        doc.setdefault("locations", [])
        doc.setdefault("revision", 0)
        return doc, {"state": "ok", "detail": ""}

    @staticmethod
    def _blank() -> Dict[str, Any]:
        return {"schema": SCHEMA, "version": SCHEMA_VERSION, "revision": 0, "entries": [], "locations": []}

    def state(self) -> Dict[str, str]:
        return self._read()[1]

    @property
    def usable(self) -> bool:
        return self.state()["state"] in ("empty", "ok")

    def revision(self) -> int:
        return int(self._read()[0].get("revision") or 0)

    def _entries(self, doc: Dict[str, Any]) -> List[Entry]:
        out: List[Entry] = []
        for d in doc.get("entries", []):
            try:
                out.append(entry_from_stored(d))
            except ContextError:
                continue                       # a hand-edited entry that no longer validates is not applied (and is kept in the file)
        return out

    def list(self, *, kind: Optional[str] = None, level: Optional[str] = None, ref: Optional[str] = None, enabled: Optional[bool] = None) -> List[Entry]:
        doc, st = self._read()
        if st["state"] not in ("empty", "ok"):
            return []
        rows = self._entries(doc)
        return [e for e in rows if (kind is None or e.kind == kind) and (level is None or e.level == level) and (ref is None or e.ref == ref)
                and (enabled is None or e.enabled == enabled)]

    def get(self, entry_id: str) -> Optional[Entry]:
        return next((e for e in self.list() if e.id == entry_id), None)

    # ── writing ───────────────────────────────────────────────────────────────────────────────────────────
    def _mutate(self, fn, *, actor: str, event: str, detail: Optional[Dict[str, Any]] = None):
        files.ensure_private_dir(self.dir)
        with locks.file_lock(str(self._lock_path), timeout=10.0):
            doc, st = self._read()
            if st["state"] not in ("empty", "ok"):
                raise ContextError("store_unavailable", f"Your context file cannot be used ({st['state']}). Nothing was changed.")
            result = fn(doc)
            doc["revision"] = int(doc.get("revision") or 0) + 1
            files.atomic_write(self.path, json.dumps(doc, sort_keys=True, indent=1, ensure_ascii=False).encode("utf-8"))
            self._audit(event, actor, **(detail or {}))
            return result

    def _audit(self, event: str, actor: str, **kw: Any) -> None:
        rec = {"ts": round(self._clock(), 3), "event": event, "actor": actor, **{k: v for k, v in kw.items() if isinstance(v, (str, int, float, bool))}}
        try:
            files.locked_append(self.audit_path, json.dumps(rec, sort_keys=True) + "\n")
        except OSError:
            pass                                # the audit is best effort here; the content change itself is atomic

    def add(self, data: Dict[str, Any], *, actor: str = "user", source: Optional[str] = None) -> Entry:
        entry = validate_entry(data, source=source)

        def fn(doc):
            if len(doc["entries"]) >= MAX_ENTRIES:
                raise ContextError("too_many", f"You can keep {MAX_ENTRIES} entries; remove some first.")
            doc["entries"].append(entry.to_dict())
            return entry
        return self._mutate(fn, actor=actor, event="add", detail={"entry_id": entry.id, "kind": entry.kind, "level": entry.level, "source": entry.source})

    def add_many(self, rows: Iterable[Dict[str, Any]], *, actor: str, source: str, enabled: Optional[bool] = None) -> List[Entry]:
        entries = [validate_entry({**r, **({"enabled": enabled} if enabled is not None else {})}, source=source) for r in rows]

        def fn(doc):
            if len(doc["entries"]) + len(entries) > MAX_ENTRIES:
                raise ContextError("too_many", f"You can keep {MAX_ENTRIES} entries; remove some first.")
            doc["entries"].extend(e.to_dict() for e in entries)
            return entries
        return self._mutate(fn, actor=actor, event="add_many", detail={"count": len(entries), "source": source})

    def update(self, entry_id: str, patch: Dict[str, Any], *, actor: str = "user", expected_version: Optional[int] = None) -> Entry:
        def fn(doc):
            for i, d in enumerate(doc["entries"]):
                if d.get("id") == entry_id:
                    cur = entry_from_stored(d)
                    if expected_version is not None and cur.version != expected_version:
                        raise ContextError("stale", "This entry was changed somewhere else. Reload it and try again.")
                    new = validate_entry(patch, existing=cur)
                    doc["entries"][i] = new.to_dict()
                    return new
            raise ContextError("not_found", "No such entry.")
        return self._mutate(fn, actor=actor, event="update", detail={"entry_id": entry_id})

    def set_enabled(self, entry_id: str, enabled: bool, *, actor: str = "user") -> Entry:
        return self.update(entry_id, {"enabled": bool(enabled)}, actor=actor)

    def delete(self, entry_id: str, *, actor: str = "user") -> bool:
        def fn(doc):
            n = len(doc["entries"])
            doc["entries"] = [d for d in doc["entries"] if d.get("id") != entry_id]
            return len(doc["entries"]) != n
        return self._mutate(fn, actor=actor, event="delete", detail={"entry_id": entry_id})

    def clear(self, *, actor: str = "user", include_locations: bool = True) -> int:
        """"Remove all my context": entries and remembered folders. Audited, and the audit says how many."""
        def fn(doc):
            n = len(doc["entries"])
            doc["entries"] = []
            if include_locations:
                doc["locations"] = []
            return n
        return self._mutate(fn, actor=actor, event="clear", detail={})

    def recover(self, *, actor: str = "user") -> Dict[str, str]:
        """After the person chose to start again: keep the unusable file aside (never overwritten) and begin with an empty one."""
        files.ensure_private_dir(self.dir)
        with locks.file_lock(str(self._lock_path), timeout=10.0):
            _, st = self._read()
            if st["state"] in ("empty", "ok"):
                return st
            aside = self.dir / f"{FILE}.unusable-{int(self._clock())}"
            if self.path.exists():
                shutil.copy2(self.path, aside)
                files.make_private(aside)
            files.atomic_write(self.path, json.dumps(self._blank(), indent=1).encode("utf-8"))
            self._audit("recover", actor, was=st["state"])
        return self.state()

    # ── remembered folder locations (no authority: a hint for "register again") ───────────────────────────
    def locations(self) -> List[Dict[str, Any]]:
        doc, st = self._read()
        return list(doc.get("locations", [])) if st["state"] in ("empty", "ok") else []

    def remember_location(self, path: str, label: str = "", *, actor: str = "user") -> Dict[str, Any]:
        p = str(path or "")
        if not p or len(p) > 1024 or "\x00" in p or not (posixpath.isabs(p) or ntpath.isabs(p)):
            raise ContextError("bad_location", "Give the full path of a folder.")
        rec = {"path": p, "label": str(label or "")[:80], "remembered": round(self._clock(), 3)}

        def fn(doc):
            locs = [l for l in doc["locations"] if l.get("path") != p]
            locs.append(rec)
            doc["locations"] = locs[-MAX_LOCATIONS:]
            return rec
        return self._mutate(fn, actor=actor, event="remember_location", detail={})

    def forget_location(self, path: str, *, actor: str = "user") -> bool:
        def fn(doc):
            n = len(doc["locations"])
            doc["locations"] = [l for l in doc["locations"] if l.get("path") != path]
            return len(doc["locations"]) != n
        return self._mutate(fn, actor=actor, event="forget_location", detail={})

    # ── conflicts at save time ────────────────────────────────────────────────────────────────────────────
    def conflicts(self) -> List[Dict[str, Any]]:
        """Enabled entries with the same kind, scope and key but different values: the person should pick one."""
        seen: Dict[Tuple[str, str, str, str], List[Entry]] = {}
        for e in self.list(enabled=True):
            if e.kind in ("note", "objective", "convention") and not e.key:
                continue
            if e.kind == "convention":
                continue                         # conventions are a list of rules, each with its own id
            seen.setdefault((e.kind, e.level, e.ref, e.key.lower() if e.kind == "term" else e.key), []).append(e)
        out = []
        for (kind, level, ref, key), rows in seen.items():
            if len(rows) > 1 and len({json.dumps(r.value, sort_keys=True) for r in rows}) > 1:
                out.append({"kind": kind, "level": level, "ref": ref, "key": key, "entry_ids": [r.id for r in rows]})
        return out


def in_container(env: Optional[Mapping[str, str]] = None) -> bool:
    return ((os.environ if env is None else env).get(ENV_CONTAINER) or "").strip() == "1"


def _move_in(old: Path, new: Path) -> None:
    """Move what an earlier version kept in ``old`` (the model authorizations are in the same folder). A file that ``new`` already has is never
    replaced, and what was moved does not stay behind: a person who removes their context must not find it again."""
    files.ensure_private_dir(new)
    with locks.file_lock(str(new / (FILE + ".lock")), timeout=10.0):
        for src in sorted(old.iterdir()) if old.is_dir() else ():
            if src.suffix == ".lock" or src.is_symlink() or not src.is_file():
                continue
            if os.path.lexists(new / src.name):
                logging.getLogger("agentic_os.user_context").warning("%s was not moved: %s is already there and is the one used. Both are kept.", src, new / src.name)
                continue
            files.atomic_write(new / src.name, files.read_regular(src))
            src.unlink()


def from_env(env: Optional[Mapping[str, str]] = None) -> UserContextStore:
    """The store of this installation. In a container image the home folder goes with the container, so it is kept beside the authority database."""
    values = os.environ if env is None else env
    home, authority = Path(default_dir(env)), (values.get("AGENTIC_OS_AUTHORITY_DB") or "").strip()
    if not in_container(env) or (values.get(ENV_DIR) or "").strip() or not posixpath.isabs(authority):
        return UserContextStore(home)
    kept = Path(authority).parent / "context"
    try:
        _move_in(home, kept)
    except OSError as e:
        logging.getLogger("agentic_os.user_context").warning("your context stays in %s: %s cannot be used (%s)", home, kept, type(e).__name__)
        return UserContextStore(home)
    return UserContextStore(kept)
