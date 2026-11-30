"""Machine-generated inventory of every code path that can cause an external effect, and the record of how each is enforced.

``scan()`` walks the shipped Python (``agentic_os/``, ``integrations/``, ``apps/``; tests excluded) with ``ast`` and reports, per module and per top-level
symbol, the call sites that can reach something outside the process: HTTP and socket clients, SMTP/IMAP, subprocesses, ``*_from_env`` client factories, and
the side-effecting capabilities the gateway registers. It decides nothing about enforcement. ``boundary_decisions.yaml`` (hand-written, reviewed) says, per
module, which provider it talks to, what kind of effect it has, how it is enforced and what is planned; :func:`build` merges the two into
``boundary_inventory.yaml`` (generated, never edited by hand). ``tests/test_boundary_inventory.py`` regenerates it and fails on any difference, and fails
when the scan finds a module or capability the decisions do not name: a new code path that can reach a provider is an explicit decision, not an accident.

Enforcement classes (the vocabulary the tests check):

* ``GUARDED``              the effect is performed only behind ``OutboundBoundary`` (a dispatch ticket from the shared mint), or the client refuses to act
                           without one in the production profile (``dispatch_guard``); the item's test is named.
* ``EQUIVALENT``           not behind the boundary, but a test shows the same properties (per-action approval bound to the content, idempotency, audit, the
                           tenant kill switch, no provider call without it); the test is named.
* ``LEGACY-PROPOSE-ONLY``  proposes a change; it never reaches a provider from this code path; a test proves it cannot execute.
* ``DIRECT-CLIENT``        a provider client that can act without the boundary. Allowed only for the items listed with an owner decision or a migration plan.
* ``READ-ONLY``            reads, or sends a request that changes nothing at the provider (an inference call, a query posted as JSON); the note says which.
* ``LOCAL``                a local process, or a call to a service of this deployment (a peer operator, the control plane, the user's own secret store): not a third-party
                           provider. The provider-facing effects of those peers are inventoried at their own modules.
* ``TEST-ONLY``            reachable only from tests, simulators or demonstrations.

Effect kinds: ``read``, ``write``, ``send`` (a message to a person), ``charge`` (money moves), ``publish`` (content made public), ``exec`` (a local process).
"""
from __future__ import annotations

import ast
import json
import pathlib
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCAN_ROOTS = ("agentic_os", "integrations", "apps")
SCHEMA = "aos.boundary-inventory/v1"
DECISIONS_PATH = ROOT / "agentic_os" / "integration" / "boundary_decisions.yaml"
INVENTORY_PATH = ROOT / "agentic_os" / "integration" / "boundary_inventory.yaml"

ENFORCEMENTS = ("GUARDED", "EQUIVALENT", "LEGACY-PROPOSE-ONLY", "DIRECT-CLIENT", "READ-ONLY", "LOCAL", "TEST-ONLY")
EFFECTS = ("read", "write", "send", "charge", "publish", "exec")
#: severity order: what a module's overall effect is when it has several
SEVERITY = {"read": 0, "exec": 1, "write": 2, "publish": 3, "send": 4, "charge": 5}

#: imports that give a module a way to reach outside the process; the key is the module name, the value its family
NET_MODULES = {
    "httpx": "http", "requests": "http", "urllib3": "http", "aiohttp": "http", "http.client": "http", "urllib.request": "http",
    "smtplib": "smtp", "imaplib": "imap", "poplib": "imap", "socket": "socket", "websockets": "socket", "ftplib": "socket", "paramiko": "ssh",
    "boto3": "aws", "stripe": "stripe", "slack_sdk": "slack", "telegram": "telegram", "twilio": "twilio", "tweepy": "twitter",
    "googleapiclient": "google", "subprocess": "subprocess",
}
_WRITE_VERBS = {"post", "put", "patch", "delete"}
_SEND_ATTRS = {"sendmail", "send_message"}
_EXEC = ("run", "Popen", "check_output", "check_call", "call", "create_subprocess_exec", "create_subprocess_shell")
#: a method or function with one of these names is a provider seam even when the transport is injected (the HTTP call is made by whatever is passed in): it is
#: listed so a sender cannot hide behind an injected client. The effect kind is by name.
SEAM_NAMES = {
    "send": "send", "send_text": "send", "send_audio": "send", "send_file": "send", "send_email": "send", "send_outreach": "send", "send_all": "send",
    "send_onboarding": "send", "post_message": "send", "notify_status": "send", "notify_failed": "send", "publish": "publish", "publish_facebook": "publish",
    "publish_instagram": "publish", "publish_handler": "publish", "refund": "charge", "charge": "charge", "post_json": "write",
}
_SOCKET_LIKE = ("create_connection", "socket", "connect", "Client", "AsyncClient", "Session", "ClientSession", "HTTPConnection", "HTTPSConnection", "SMTP", "SMTP_SSL",
                "IMAP4", "IMAP4_SSL", "client", "WebClient")


@dataclass
class Site:
    line: int
    call: str
    kind: str                               # read | write | send | exec | unknown
    guarded: bool = False                   # inside a function that carries ``@provider_effect`` or calls ``require_dispatch``


@dataclass
class Found:
    path: str
    imports: List[str] = field(default_factory=list)                # the net modules imported (any scope)
    symbols: Dict[str, List[Site]] = field(default_factory=dict)    # top-level symbol -> its effect sites
    from_env: List[str] = field(default_factory=list)               # `*_from_env` / `*_from_environment` factory names
    capabilities: List[str] = field(default_factory=list)           # side-effecting gateway capabilities declared in the module


def _dotted(node: ast.AST) -> str:
    parts: List[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    elif isinstance(node, ast.Call):
        parts.append(_dotted(node.func) + "()")
    return ".".join(reversed(parts))


def _str_of(node: Optional[ast.AST]) -> str:
    return node.value.upper() if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def _net_root(name: str) -> str:
    for k in sorted(NET_MODULES, key=len, reverse=True):
        if name == k or name.startswith(k + "."):
            return k
    return ""


PRAGMA = "# boundary: read"        # on the line of a call: this request changes nothing at the provider (a search query, an OAuth token request); say why after it


class _Visitor(ast.NodeVisitor):
    def __init__(self, lines: Sequence[str] = (), helpers: Optional[Dict[str, bool]] = None) -> None:
        self.lines = lines
        self.helpers = helpers or {}               # module-level transport helpers (name -> guarded): a call with a literal write verb is a write site of the caller
        self.alias: Dict[str, str] = {}          # local name -> the dotted module or module.attr it stands for
        self.imports: set = set()
        self.stack: List[str] = []
        self.guard_depth = 0
        self.in_decorator = 0
        self.sites: Dict[str, List[Site]] = {}
        self.from_env: List[str] = []
        self.caps: List[str] = []

    # imports, in any scope
    def visit_Import(self, node: ast.Import) -> None:
        for a in node.names:
            root = _net_root(a.name)
            if root:
                self.imports.add(root)
                self.alias[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
                if not a.asname and "." in a.name:
                    self.alias[a.name] = a.name

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        mod = node.module or ""
        if node.level:                                                        # a relative import is this package's own code, not a client library
            return
        for a in node.names:
            full = f"{mod}.{a.name}" if mod else a.name
            r = _net_root(mod) or _net_root(full)
            if r:
                self.imports.add(r)
                self.alias[a.asname or a.name] = full

    # scope
    def _enter(self, node: Any, name: str, skip_decorators: bool = False) -> None:
        if not self.stack and name.endswith(("_from_env", "_from_environment")) and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self.from_env.append(name)
        self.stack.append(name)
        if skip_decorators:
            for field_name, value in ast.iter_fields(node):
                if field_name == "decorator_list":
                    continue
                for child in (value if isinstance(value, list) else [value]):
                    if isinstance(child, ast.AST):
                        self.visit(child)
        else:
            self.generic_visit(node)
        self.stack.pop()

    @staticmethod
    def _is_guarded(node: Any) -> bool:
        """A function is guarded when it carries ``@provider_effect(...)`` or calls ``require_dispatch(...)`` in its body."""
        for d in node.decorator_list:
            f = d.func if isinstance(d, ast.Call) else d
            if getattr(f, "id", getattr(f, "attr", "")) == "provider_effect":
                return True
        for n in ast.walk(node):
            if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", "")) == "require_dispatch":
                return True
        return False

    @staticmethod
    def _is_stub(node: Any) -> bool:
        """An interface declaration (a Protocol method or an abstract one): a docstring, ``...``, ``pass`` or ``raise NotImplementedError`` and nothing else."""
        body = [n for n in node.body if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, (str, type(Ellipsis))))]
        return all(isinstance(n, ast.Pass) or (isinstance(n, ast.Raise) and "NotImplementedError" in ast.dump(n)) for n in body)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        guarded = self._is_guarded(node)
        if node.name in SEAM_NAMES and not self._is_stub(node):
            self.sites.setdefault(self.stack[0] if self.stack else node.name, []).append(Site(node.lineno, f"def {node.name}", SEAM_NAMES[node.name], guarded or self.guard_depth > 0))
        for d in node.decorator_list:                  # a route decorator (@app.post("/x")) declares an endpoint of this server; it is not an outbound call
            self.in_decorator += 1
            self.visit(d)
            self.in_decorator -= 1
        self.guard_depth += 1 if guarded else 0
        self._enter(node, node.name, skip_decorators=True)
        self.guard_depth -= 1 if guarded else 0

    visit_AsyncFunctionDef = visit_FunctionDef            # type: ignore[assignment]

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        governed = any(getattr(b, "id", getattr(b, "attr", "")) in ("GovernedAdapter", "ClientAdapter") for b in node.bases)
        self.guard_depth += 1 if governed else 0         # a ``GovernedAdapter`` acts only with a ticket (``deliver`` verifies it): its sites are guarded by construction
        self._enter(node, node.name)
        self.guard_depth -= 1 if governed else 0

    # call sites
    def visit_Call(self, node: ast.Call) -> None:
        self._capability(node)
        site = self._classify(node) if not self.in_decorator else None
        if site is not None:
            helper_guarded = site[0].split("(")[0] in self.helpers and self.helpers[site[0].split("(")[0]]
            self.sites.setdefault(self.stack[0] if self.stack else "<module>", []).append(Site(node.lineno, site[0], site[1], self.guard_depth > 0 or bool(helper_guarded)))
        self.generic_visit(node)

    def _capability(self, node: ast.Call) -> None:
        name = getattr(node.func, "id", getattr(node.func, "attr", ""))
        if name != "CapabilityManifest" or not node.args:
            return
        if not isinstance(node.args[0], ast.Constant):                           # a manifest built in a loop or a helper: named by its module, not by a literal
            if any(k.arg == "side_effecting" for k in node.keywords):
                self.caps.append("<capabilities>")
            return
        if any(k.arg == "side_effecting" and not (isinstance(k.value, ast.Constant) and k.value.value is False) for k in node.keywords):
            self.caps.append(str(node.args[0].value))

    def _resolve(self, dotted: str) -> str:
        head, _, rest = dotted.partition(".")
        base = self.alias.get(head)
        if base is None:
            return ""
        return f"{base}.{rest}" if rest else base

    def _pragma_read(self, node: ast.Call) -> bool:
        return 0 < node.lineno <= len(self.lines) and PRAGMA in self.lines[node.lineno - 1]

    def _classify(self, node: ast.Call) -> Optional[Tuple[str, str]]:
        r = self._classify_call(node)
        if r is not None and r[1] in ("write", "send", "unknown") and self._pragma_read(node):
            return (r[0], "read")
        return r

    def _helper_call(self, node: ast.Call, dotted: str) -> Optional[Tuple[str, str]]:
        name = dotted.rsplit(".", 1)[-1]
        if name not in self.helpers or (("." in dotted) and not dotted.startswith("self.")):
            return None
        verb = next((_str_of(k.value) for k in node.keywords if k.arg == "method"), "") or (_str_of(node.args[0]) if node.args else "")
        if verb in ("POST", "PUT", "PATCH", "DELETE"):
            return (f"{name}({verb})", "read" if self._pragma_read(node) else "write")
        return None

    def _classify_call(self, node: ast.Call) -> Optional[Tuple[str, str]]:
        dotted = _dotted(node.func)
        if not dotted:
            return None
        h = self._helper_call(node, dotted)
        if h is not None:
            return h
        full = self._resolve(dotted)
        last = dotted.rsplit(".", 1)[-1]
        method = next((_str_of(kw.value) for kw in node.keywords if kw.arg == "method"), "")
        if full and _net_root(full):
            fam = NET_MODULES[_net_root(full)]
            flast = full.rsplit(".", 1)[-1]
            if fam == "subprocess":
                return (full, "exec") if flast in _EXEC else None
            if flast in _WRITE_VERBS:
                return (full, "write")
            if flast in ("get", "head", "options"):
                return (full, "read")
            if flast in ("request", "stream") and node.args and _str_of(node.args[0]):
                return (full, "write" if _str_of(node.args[0]) in ("POST", "PUT", "PATCH", "DELETE") else "read")
            if flast == "Request":
                m = method or ("POST" if any(k.arg == "data" for k in node.keywords) else "GET")
                return (full, "write" if m in ("POST", "PUT", "PATCH", "DELETE") else "read")
            if flast == "urlopen":
                return (full, "unknown")
            if flast in ("SMTP", "SMTP_SSL"):
                return (full, "send")
            if flast in _SOCKET_LIKE or fam in ("aws", "stripe", "slack", "telegram", "twilio", "twitter", "google"):
                return (full, "unknown")
            return None
        # a method call on an object a client library made: only the verbs that change something are noted
        if self.imports and "." in dotted:
            if last in _WRITE_VERBS:
                return (dotted, "write")
            if last in _SEND_ATTRS:
                return (dotted, "send")
            if last == "request" and node.args and _str_of(node.args[0]):
                return (dotted, "write" if _str_of(node.args[0]) in ("POST", "PUT", "PATCH", "DELETE") else "read")
        return None


def _py_files() -> List[pathlib.Path]:
    out: List[pathlib.Path] = []
    for r in SCAN_ROOTS:
        base = ROOT / r
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*.py")):
            parts = set(p.relative_to(ROOT).parts)
            n = p.name
            if parts & {"__pycache__", "node_modules", ".venv", "tests"} or n.startswith("test_") or n == "conftest.py" or n.endswith("_test.py"):
                continue
            out.append(p)
    return out


def scan() -> Dict[str, Found]:
    """Every shipped module that has at least one effect site, ``*_from_env`` factory or side-effecting capability. Keys are repo-relative posix paths."""
    found: Dict[str, Found] = {}
    for p in _py_files():
        rel = p.relative_to(ROOT).as_posix()
        try:
            tree = ast.parse(p.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        lines = p.read_text(encoding="utf-8").splitlines()
        v = _Visitor(lines)
        v.visit(tree)
        top = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        helpers = {name: _Visitor._is_guarded(top[name]) for name, ss in v.sites.items()
                   if name in top and any(s.kind in ("write", "unknown") and not s.call.startswith("def ") for s in ss)}
        if helpers:                                                                   # a second pass sees the calls into a module's own transport helper
            v = _Visitor(lines, helpers)
            v.visit(tree)
        if not (v.sites or v.from_env or v.caps):
            continue
        found[rel] = Found(rel, sorted(v.imports), v.sites, v.from_env, v.caps)
    return found


def overall(kinds: Iterable[str]) -> str:
    ks = [k for k in kinds if k in SEVERITY]
    return max(ks, key=SEVERITY.__getitem__) if ks else ""


# ═══ merge with the decisions ═══════════════════════════════════════════════════════════════════════════
def load_decisions(path: pathlib.Path = DECISIONS_PATH) -> Dict[str, Any]:
    import yaml   # noqa: PLC0415
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def match(decisions: Dict[str, Any], rel: str) -> Optional[Dict[str, Any]]:
    """The decision for a module: its own entry, else the directory entries that name it, shortest first. A more specific directory entry adds to a general one
    that is a DIRECT-CLIENT decision (it inherits the owner decision and the plan); an entry that decides something else (read-only, local, test-only) replaces it."""
    mods = decisions.get("modules") or {}
    if rel in mods:
        return mods[rel]
    merged: Optional[Dict[str, Any]] = None
    for pat in sorted((p for p in (decisions.get("prefixes") or {}) if rel.startswith(p)), key=len):
        d = decisions["prefixes"][pat]
        if merged is None or (d.get("enforcement") not in (None, "DIRECT-CLIENT")):
            merged = dict(d)
        else:
            merged = {**merged, **d}
    return merged


WRITE_LIKE = ("write", "send", "publish", "charge")


def _derive(sites: List[Site], sym_is_cap: bool) -> Optional[Dict[str, Any]]:
    """A symbol that has no write, send, publish or charge site needs no decision of its own: reads are READ-ONLY, a local process is LOCAL. Anything else must be decided."""
    if sym_is_cap or any(s.kind in WRITE_LIKE for s in sites):
        return None
    if any(s.kind == "exec" for s in sites) and not any(s.kind in ("read", "unknown") for s in sites):
        return {"enforcement": "LOCAL", "effect": "exec", "note": "derived: starts a local process; no provider is reached from this symbol"}
    return {"enforcement": "READ-ONLY", "effect": "read", "note": "derived: no write, send, publish or charge call site was found in this symbol"}


def build(found: Optional[Dict[str, Found]] = None, decisions: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The inventory document: one row per (module, symbol) with its detected effect sites and the recorded decision. A symbol with a write-like site and no
    decision carries ``enforcement: UNDECIDED`` (the test fails on it; the file is still written so a reviewer sees it)."""
    found = scan() if found is None else found
    decisions = load_decisions() if decisions is None else decisions
    rows: List[Dict[str, Any]] = []
    for rel in sorted(found):
        f = found[rel]
        d = match(decisions, rel)
        per_symbol = (d or {}).get("symbols") or {}
        for sym in sorted(set(f.symbols) | set(f.from_env) | set(f.capabilities)):
            sites = f.symbols.get(sym, [])
            is_cap = sym in f.capabilities
            explicit = sym in per_symbol
            factory = rel in (decisions.get("modules") or {}) and sym in f.from_env and not sites          # a ``*_from_env`` factory builds the module's client: it is enforced as that client is
            derived = None if explicit or factory or (d and (d.get("enforcement") in ("LEGACY-PROPOSE-ONLY",) or is_cap)) else _derive(sites, is_cap)
            o = {**(d or {}), **(per_symbol.get(sym) or {})} if derived is None else {**derived}
            o.pop("symbols", None)
            rows.append({
                "path": rel, "symbol": sym, "kind": "capability" if is_cap else ("from_env" if sym in f.from_env and not sites else "client"),
                "detected": sorted({s.kind for s in sites}) or (["capability"] if is_cap else []), "sites": len(sites), "detected_max": overall(s.kind for s in sites),
                "unguarded_writes": sum(1 for s in sites if s.kind in WRITE_LIKE and not s.guarded),
                "provider": o.get("provider", ""), "effect": o.get("effect", ""), "enforcement": o.get("enforcement", "UNDECIDED"), "derived": derived is not None,
                "transport": bool(o.get("transport", False)), "evidence": list(o.get("evidence") or []), "owner_decision": bool(o.get("owner_decision", False)),
                "plan": " ".join(str(o.get("plan", "")).split()), "note": " ".join(str(o.get("note", "")).split()),
            })
    counts: Dict[str, int] = {}
    for r in rows:
        counts[r["enforcement"]] = counts.get(r["enforcement"], 0) + 1
    return {"schema": SCHEMA, "counts": dict(sorted(counts.items())), "rows": rows}


def dump(doc: Dict[str, Any]) -> str:
    """Stable text form: one row per line (JSON flow mappings are valid YAML), so diffs stay readable and the file round-trips through ``yaml.safe_load``."""
    head = [f"# {doc['schema']}: GENERATED by agentic_os/integration/boundary_scan.py from a scan of the shipped code and boundary_decisions.yaml.",
            "# Do not edit by hand: python -m agentic_os.integration.boundary_scan --write. tests/test_boundary_inventory.py fails when this file differs from a fresh build.",
            f"schema: {doc['schema']}", f"counts: {json.dumps(doc['counts'], sort_keys=True)}", "rows:"]
    return "\n".join(head + ["  - " + json.dumps(r, sort_keys=True, ensure_ascii=False) for r in doc["rows"]]) + "\n"


def undecided(doc: Dict[str, Any]) -> List[str]:
    return [f"{r['path']}::{r['symbol']}" for r in doc["rows"] if r["enforcement"] not in ENFORCEMENTS]


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse   # noqa: PLC0415
    ap = argparse.ArgumentParser(description="Generate the boundary inventory")
    ap.add_argument("--write", action="store_true", help="write agentic_os/integration/boundary_inventory.yaml")
    ap.add_argument("--list", action="store_true", help="list the modules the decisions do not cover yet")
    a = ap.parse_args(argv)
    doc = build()
    if a.write:
        INVENTORY_PATH.write_text(dump(doc), encoding="utf-8")
    print(json.dumps(doc["counts"], sort_keys=True), f"rows={len(doc['rows'])}", f"undecided={len(undecided(doc))}")
    if a.list:
        for u in undecided(doc):
            print("UNDECIDED", u)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
