"""Production runtime wiring — drive the LIVE agentic-app operators over HTTP.

`build_production_runtime(operators)` turns a map of `operator_name -> base_url` (in deployment,
parsed from `modules.yaml`) into a runnable `MissionRuntime`:

  1. **discover** — `GET {base}/capabilities` from each operator and register its manifest, so the
     planner reasons over the real fleet's capabilities (no hand-maintained mirror);
  2. **drive** — `HTTPOperatorClient` invokes `POST {base}/invoke` over the same capability contract.

`fetch` (GET) and `transport` (POST) are injectable, so the wiring is provable end-to-end without a
single live service — a fake operator app per name, driven exactly as production would drive it.
"""
from __future__ import annotations

from typing import Callable

from .compensation import coerce as coerce_compensation
from .executor import Executor
from .factory import default_planner
from .operators import HTTPOperatorClient
from .planner import Planner
from .registry import CapabilityRegistry
from .runtime import MissionRuntime
from .event_backends import build_durable_event_store
from .store import EventStore
from .types import CapabilityManifest, CapabilitySpec, NodeCost
from .util import Fetch, Transport, get_json

DiscoverFetch = Callable[[str], dict]  # GET a URL -> parsed JSON


def _compensation_from_json(d: dict):
    """A remote operator's compensation declaration -> (spec, malformed). MALFORMED fails CLOSED: the spec is
    dropped AND the legacy ``undo`` is ignored (``_spec_from_json``), so a bad declaration (e.g. PRESERVE with
    supported:true) can never leave the action reversible."""
    try:
        return coerce_compensation(d.get("compensation")), False
    except (TypeError, ValueError):
        return None, True


def _spec_from_json(d: dict) -> CapabilitySpec:
    c = d.get("cost") or {}
    comp, malformed = _compensation_from_json(d)
    return CapabilitySpec(
        name=d["name"], operator=d.get("operator", ""),
        inputs=d.get("inputs") or {}, outputs=d.get("outputs") or {},
        cost=NodeCost(usd=c.get("usd", 0.0), latency_ms=c.get("latency_ms", 0),
                      tokens=c.get("tokens", 0), human_minutes=c.get("human_minutes", 0.0)),
        permissions=d.get("permissions") or [], deterministic=d.get("deterministic", True),
        side_effecting=d.get("side_effecting", False), undo=None if malformed else d.get("undo"),
        compensation=comp, irreversible=bool(d.get("irreversible", False)) or malformed,
        irreversible_note=("malformed compensation declaration (failed closed)" if malformed
                           else str(d.get("irreversible_note") or "")),
        approval_required=d.get("approval_required", False), confidence=d.get("confidence", 0.9),
        estimated_value=d.get("estimated_value", "medium"), provides=d.get("provides") or [],
        embedding=d.get("embedding") or [],
    )


def _manifest_from_json(d: dict) -> CapabilityManifest:
    specs = [_spec_from_json(s) for s in d.get("capabilities", [])]
    for sp in specs:   # a remote manifest can only speak for itself
        if sp.operator and sp.operator != d["operator"]:
            raise ValueError(f"capability {sp.name!r} declares operator {sp.operator!r} "
                             f"inside the {d['operator']!r} manifest")
    return CapabilityManifest(operator=d["operator"], capabilities=specs)


def discover(operators: dict[str, str], *, fetch: DiscoverFetch | None = None,
             timeout: float = 10.0) -> tuple[CapabilityRegistry, dict[str, str]]:
    """GET /capabilities from each operator; return (registry, resolve-map keyed by the operator
    name each manifest DECLARES) — so node.operator always resolves to the right base URL even if
    the caller's dict key differs from the declared operator name."""
    _fetch: DiscoverFetch = fetch or (lambda url: get_json(url, timeout))
    reg = CapabilityRegistry()
    resolve: dict[str, str] = {}
    for key, base in operators.items():
        base = base.rstrip("/")
        manifest = _manifest_from_json(_fetch(f"{base}/capabilities"))
        # the operator name is fixed by configuration, not by what the remote document says about itself
        if manifest.operator != key:
            raise ValueError(f"operator at {key!r} declares itself as {manifest.operator!r}")
        if manifest.operator in resolve and resolve[manifest.operator] != base:
            raise ValueError(f"operator {manifest.operator!r} is claimed by a second endpoint")
        reg.register(manifest)
        resolve[manifest.operator] = base
    return reg, resolve


def operators_from_modules(modules: list[dict], *, host: str = "localhost", scheme: str = "http",
                           url_for: Callable[[dict], str] | None = None) -> dict[str, str]:
    """Build the operator base-URL map from `modules.yaml` entries (each `{name, port, ...}`).

    Single-host default (`scheme://host:port`); pass `url_for` for a per-app host map or a
    service-name scheme (compose / multi-host). Keys are the module names; `discover()` re-keys by
    the operator name each manifest declares, so a name mismatch here is harmless."""
    out: dict[str, str] = {}
    for m in modules:
        name = m.get("name")
        if not name:
            continue
        if url_for is not None:
            out[name] = url_for(m)
        elif m.get("port"):
            out[name] = f"{scheme}://{host}:{m['port']}"
    return out


def build_production_runtime(operators: dict[str, str], *, fetch: DiscoverFetch | None = None,
                             transport: Transport | None = None, planner: Planner | None = None,
                             store=None, store_path: str | None = None) -> MissionRuntime:
    """Assemble a MissionRuntime that plans over — and executes against — the live operator fleet.

    Persistence **fails closed**: production requires an explicit durable event-store backend
    (``MISSION_EVENT_BACKEND=jsonl|duckdb|postgres``) — never an opportunistic default — so a deployment's
    persistence semantics are reproducible from its configuration alone. Only ``jsonl`` (with
    ``MISSION_EVENT_PATH``) can run missions; see ``build_durable_event_store``. Pass ``store=`` to inject a
    pre-built store explicitly (tests / embedded); a file log opened with ``anchor=False`` is refused."""
    if isinstance(store, EventStore) and store._path and store._anchor is None:
        raise RuntimeError("a production runtime needs the event log's anchor: open the log without anchor=False")
    registry, resolve = discover(operators, fetch=fetch)
    client = HTTPOperatorClient(resolve=resolve, transport=transport)
    return MissionRuntime(registry, Executor(client),
                          store=build_durable_event_store(store_path) if store is None else store,
                          planner=planner or default_planner())
