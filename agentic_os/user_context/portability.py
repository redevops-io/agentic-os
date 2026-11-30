"""Export, import preview and import apply for a context pack (``aos.context-pack/v1``), a local file operation only.

A pack from another person, another machine or an AI is UNTRUSTED input, however it reached the screen. So:

* Import is two steps. ``preview_import`` validates every entry (shape, size, reserved keys, credentials) and shows what would be added, what is already
  there, and what would conflict with an existing entry. Nothing is written.
* ``apply_import`` adds the entries the person chose, each DISABLED and marked ``source: "imported"``; the person turns them on one by one. A pack can
  therefore never change a workflow by being opened.
* Remembered folder locations are not exported (they are private paths); ids and times are not part of a pack's identity (its digest covers content only).
"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional

from .model import MAX_ENTRIES, PACK_SCHEMA, ContextError, Entry, canonical, digest_of, validate_entry
from .store import UserContextStore

MAX_PACK_BYTES = 1_000_000


def export_pack(store: UserContextStore) -> Dict[str, Any]:
    entries = store.list()
    return {"schema": PACK_SCHEMA, "exported_at": round(time.time(), 3), "count": len(entries), "digest": digest_of(entries),
            "entries": [{k: v for k, v in e.to_dict().items() if k in ("kind", "level", "ref", "key", "value", "text")} | {"enabled": e.enabled} for e in entries]}


def _parse(pack: Any) -> List[Any]:
    if isinstance(pack, (str, bytes)):
        raw = pack.encode("utf-8") if isinstance(pack, str) else pack
        if len(raw) > MAX_PACK_BYTES:
            raise ContextError("too_large", "A context pack may be at most 1 MB.")
        try:
            pack = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ContextError("bad_pack", "That is not a context pack file.") from None
    if not isinstance(pack, dict) or pack.get("schema") != PACK_SCHEMA or not isinstance(pack.get("entries"), list):
        raise ContextError("bad_pack", "That is not a context pack (expected aos.context-pack/v1).")
    if len(canonical(pack)) > MAX_PACK_BYTES:
        raise ContextError("too_large", "A context pack may be at most 1 MB.")
    if len(pack["entries"]) > MAX_ENTRIES:
        raise ContextError("too_many", f"A pack may hold at most {MAX_ENTRIES} entries.")
    return pack["entries"]


def preview_import(store: UserContextStore, pack: Any) -> Dict[str, Any]:
    rows = _parse(pack)
    existing = store.list()
    seen = {(e.kind, e.level, e.ref, e.key, canonical(e.value), e.text) for e in existing}
    out: List[Dict[str, Any]] = []
    for i, r in enumerate(rows):
        try:
            e = validate_entry({k: v for k, v in (r if isinstance(r, dict) else {}).items() if k in ("kind", "level", "ref", "key", "value", "text")}, source="imported")
        except ContextError as err:
            out.append({"index": i, "status": "refused", "code": err.code, "message": err.message})
            continue
        same = (e.kind, e.level, e.ref, e.key, canonical(e.value), e.text) in seen
        clash = [x.id for x in existing if x.kind == e.kind and x.level == e.level and x.ref == e.ref and x.key == e.key and e.kind != "convention"
                 and canonical(x.value) != canonical(e.value) and x.enabled]
        out.append({"index": i, "status": "already_here" if same else ("conflicts" if clash else "new"), "kind": e.kind, "scope": e.scope_label(), "key": e.key,
                    "value": e.value, "text": e.text, "conflicts_with": clash})
    return {"count": len(rows), "new": sum(1 for o in out if o["status"] == "new"), "conflicts": sum(1 for o in out if o["status"] == "conflicts"),
            "already_here": sum(1 for o in out if o["status"] == "already_here"), "refused": sum(1 for o in out if o["status"] == "refused"), "entries": out}


def apply_import(store: UserContextStore, pack: Any, indexes: Optional[List[int]] = None, *, actor: str = "user") -> Dict[str, Any]:
    rows = _parse(pack)
    prev = preview_import(store, pack)
    chosen = set(indexes) if indexes is not None else {o["index"] for o in prev["entries"] if o["status"] in ("new", "conflicts")}
    todo = [{k: v for k, v in rows[o["index"]].items() if k in ("kind", "level", "ref", "key", "value", "text")}
            for o in prev["entries"] if o["index"] in chosen and o["status"] in ("new", "conflicts")]
    added = store.add_many(todo, actor=actor, source="imported", enabled=False) if todo else []
    return {"added": len(added), "ids": [e.id for e in added], "enabled": False,
            "message": "Imported entries are switched off. Review each one and turn on the ones you want."}
