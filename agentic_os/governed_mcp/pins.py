"""Tool pins and the schema hash.

``schema_hash`` identifies a tool as a server described it: its name, title, description, input schema, output schema and annotations
(``_meta`` is not part of it). A tool is callable only while its live hash equals the hash an operator pinned after reading it; an approval
is bound to that hash. The algorithm is the one Context Runtime's ``MCPToolDescriptor.fingerprint()`` documents and is defined here so
that this package does not depend on the version of that client (``tests`` assert the two agree when it is installed).
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
from typing import Any, Dict, Mapping, Optional

FINGERPRINT_FIELDS = ("name", "title", "description", "inputSchema", "outputSchema", "annotations")


def schema_hash(descriptor: Mapping[str, Any]) -> str:
    body = {k: descriptor.get(k) for k in FINGERPRINT_FIELDS if k in descriptor}
    if "inputSchema" not in body and "input_schema" in descriptor:
        body["inputSchema"] = descriptor["input_schema"]
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


class PinStore:
    """Pins by (server id, tool). In memory, or in a JSON file written atomically (``PinStore(path)``)."""

    def __init__(self, path: Optional[str] = None) -> None:
        self._path = path
        self._lock = threading.RLock()
        self._pins: Dict[str, Dict[str, dict]] = {}
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                self._pins = json.load(f)

    def get(self, server: str, tool: str) -> Optional[dict]:
        with self._lock:
            pin = (self._pins.get(server) or {}).get(tool)
            return dict(pin) if pin else None

    def pin(self, server: str, tool: str, schema: str, *, by: str) -> dict:
        if not str(by).strip():
            raise ValueError("a pin is made by a named person")
        with self._lock:
            entry = {"schema_hash": schema, "pinned_by": str(by).strip(), "pinned_at": time.time()}
            self._pins.setdefault(server, {})[tool] = entry
            self._save()
            return dict(entry)

    def unpin(self, server: str, tool: str) -> None:
        with self._lock:
            (self._pins.get(server) or {}).pop(tool, None)
            self._save()

    def _save(self) -> None:
        if not self._path:
            return
        directory = os.path.dirname(os.path.abspath(self._path))
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".pins-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._pins, f, sort_keys=True, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
