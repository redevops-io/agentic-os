"""Wire Mission Runtime into a control plane (or run it standalone).

`build_pilot_runtime()` assembles a runtime over the pilot operators (in-process via
LocalOperatorClient) with the env-selected planner. `mount(app)` adds the `/missions` +
`/capabilities` routers to an existing FastAPI app; `build_mission_app()` returns a standalone one.
"""
from __future__ import annotations

import os

from .api import build_router, build_capabilities_router, build_cockpit_router
from .executor import Executor
from .factory import default_planner
from .integrity import LogIntegrityError, LogUnverifiedError
from .operator_sdk import LocalOperatorClient
from .planner import Planner
from .runtime import MissionRuntime
from .event_backends import build_durable_event_store, build_event_store
from . import pilots


class EventLogUnavailable(RuntimeError):
    """The configured event log could not be opened. The text never repeats a database driver's message: it can hold the connection string."""


_EVENT_LOG_CHOICE = "MISSION_EVENT_BACKEND (jsonl with MISSION_EVENT_PATH, duckdb with MISSION_EVENT_PATH, or postgres with MISSION_EVENT_DSN)"


def _event_log_location(store_path: "str | None") -> "tuple[str, str, str]":
    """``(backend, file path, the variable it came from)`` for the mission event log, every value stripped. The path is '' for
    postgres or when none is configured."""
    env = os.environ

    def val(name: str) -> str:
        return (env.get(name, "") or "").strip()

    backend = val("MISSION_EVENT_BACKEND").lower()
    sources = [("store_path", (store_path or "").strip())]
    if not backend:
        sources.append(("MISSION_EVENT_LOG", val("MISSION_EVENT_LOG")))
    elif backend == "jsonl":
        sources += [("MISSION_EVENT_PATH", val("MISSION_EVENT_PATH")), ("MISSION_EVENT_LOG", val("MISSION_EVENT_LOG"))]
    elif backend == "duckdb":
        sources.append(("MISSION_EVENT_PATH", val("MISSION_EVENT_PATH")))
    for name, path in sources:
        if path:
            return backend, path, name
    return backend, "", ""


def _event_log_gap(store_path: "str | None") -> "str | None":
    """Production: what keeps the configured mission event log from being durable, naming the variable to set; None when it is.

    Every backend needs its own durable location: jsonl and duckdb an absolute file path (``MISSION_EVENT_PATH``, or ``store_path``;
    never ``:memory:``), postgres a DSN (``MISSION_EVENT_DSN``). Without a backend, the legacy JSONL file in ``MISSION_EVENT_LOG`` (or
    ``store_path``) is accepted, under the same rules, and opened with the same checks as ``jsonl``. A relative path is refused: it
    would put the log in the server's working directory, off the durable volume."""
    backend, path, source = _event_log_location(store_path)
    if backend == "postgres":
        return None if (os.environ.get("MISSION_EVENT_DSN", "") or "").strip() else \
            "MISSION_EVENT_DSN is not set (the database for MISSION_EVENT_BACKEND=postgres)"
    if backend not in ("", "jsonl", "duckdb"):
        return f"MISSION_EVENT_BACKEND={backend!r} is not a durable event log (use jsonl, duckdb or postgres)"
    if not path:
        if not backend:
            return f"{_EVENT_LOG_CHOICE} is not set"
        return f"MISSION_EVENT_PATH is not set (the {backend} event log file for MISSION_EVENT_BACKEND={backend})"
    if path == ":memory:":
        return f"{source} is ':memory:', which is not durable (name a {backend or 'jsonl'} event log file)"
    if not os.path.isabs(path):
        return f"{source} is not an absolute path ({path!r}): name the event log file on the durable volume, for example /data/missions.jsonl"
    return None


def _open_event_log(store_path: "str | None", *, durable: bool = False):
    try:
        if durable:
            backend, path, _ = _event_log_location(store_path)
            if backend:
                # an explicit backend: the fail-closed production selector (no memory), given the checked, stripped path
                return build_durable_event_store(path or None)
            from .event_backends import _production_log  # noqa: PLC0415 - the legacy file gets the same startup checks as jsonl
            return _production_log(path)
        return build_event_store(store_path)
    except Exception as e:  # noqa: BLE001 - any driver's error
        ours = isinstance(e, (ImportError, LogIntegrityError)) or type(e) in (RuntimeError, ValueError)
        why = str(e) if ours else (f"{type(e).__name__} (check MISSION_EVENT_DSN or MISSION_EVENT_PATH, and that this server can reach and "
                                   "write it)")
        raise EventLogUnavailable(f"the mission event log could not be opened: {why}") from None


def build_pilot_runtime(store_path: str | None = None, planner: Planner | None = None, service_resume=None,
                        authority=None) -> MissionRuntime:
    """The pilot runtime.

    In the production profile the runtime is given the durable authority guard (store and ledger in ``AGENTIC_OS_AUTHORITY_DB``,
    built by ``authority_from_env`` exactly as the Fleet and the agent gateway build theirs) unless one is passed, and its event
    log must be durable too: ``MISSION_EVENT_BACKEND`` (jsonl or duckdb with ``MISSION_EVENT_PATH``, or postgres with
    ``MISSION_EVENT_DSN``; opened by the fail-closed ``build_durable_event_store``), or the JSONL file in ``MISSION_EVENT_LOG`` or
    ``store_path`` (opened with the same directory and anchor checks as jsonl). When anything is missing it refuses to start and
    names every variable to set.

    Other profiles are unchanged: no guard is wired, and the in-process pilot operators run under a named test policy."""
    from .authority_policy import AuthorityTestPolicy  # noqa: PLC0415
    from .profile import ProfileError, is_production, missing_durable_stores  # noqa: PLC0415
    production = is_production()
    if production:
        problems = [f"{v} is not set" for v in missing_durable_stores()]
        gap = _event_log_gap(store_path)
        if gap:
            problems.append(gap)
        if problems:
            raise ProfileError(f"the mission service: AGENTIC_OS_PROFILE=production requires a durable authority store, replay store and "
                               f"event log, each on durable storage: {'; '.join(problems)}. Refusing to run missions without enforceable "
                               "authority")
        if authority is None:
            from .authority import authority_from_env  # noqa: PLC0415
            authority = authority_from_env()
    operators = pilots.build_pilot_operators()
    registry = pilots.build_pilot_registry(operators)
    client = LocalOperatorClient(operators)
    # the pilot operators are in-process stubs: outside production the runtime declares that, by name (an owner's envelope is the only authority in production)
    policy = None if production else AuthorityTestPolicy.allow_all("pilot-operators", "in-process stub pilot operators; no external system is touched")
    return MissionRuntime(registry, Executor(client), store=_open_event_log(store_path, durable=production),
                          planner=planner or default_planner(), service_resume=service_resume, test_policy=policy,
                          authority=authority)


class RehydrateFailed(RuntimeError):
    """Strict mode only: one or more in-flight missions in the log could not be restored."""


def rehydrate_in_flight(rt: MissionRuntime, strict: bool | None = None) -> list[str]:
    """Restore every non-terminal mission found in the event log; return the ids restored.

    Lenient by default: each mission that cannot be rebuilt (authority or policy the log does not record, a
    plan that no longer reproduces) is logged and quarantined (``rt.quarantined[id] = reason`` plus one
    ``MissionQuarantined`` event) and never granted authority it cannot prove; every other mission is restored.
    ``strict=True`` (or ``AGENTIC_OS_REHYDRATE_STRICT=1``) raises ``RehydrateFailed`` instead.

    A mission refused because the store CANNOT prove its log's integrity at all (no ``check_integrity``), or because the log has records and no
    anchor, is also recorded in ``rt.unverified``: it stays listed with the reason, is logged as an error, and no event is written.
    """
    import logging
    import os
    from .types import MissionState
    log = logging.getLogger(__name__)
    if strict is None:
        strict = os.environ.get("AGENTIC_OS_REHYDRATE_STRICT", "0").strip().lower() in ("1", "true", "yes")
    terminal = {MissionState.SUCCEEDED, MissionState.FAILED, MissionState.CANCELLED,
                MissionState.COMPENSATION_FAILED}
    quarantined = rt.quarantined
    restored, failed = [], []
    for mid in list(rt.store.mission_ids()):
        if mid in rt._missions:
            continue
        if rt.repo.state(mid) in terminal:
            continue
        try:
            m = rt.rehydrate_for_service(mid)     # resumable only with an explicit rt.service_resume; otherwise restored read-only
            restored.append(mid)
            created = next((e for e in rt.store.for_mission(mid) if e.type == "MissionCreated"), None)
            if created is not None and "budget" not in created.payload:
                log.warning("mission %s: no recorded budget, restored with the default", mid)
        except Exception as e:  # noqa: BLE001
            reason = f"{type(e).__name__}: {e}"
            failed.append(f"{mid}: {reason}")
            quarantined[mid] = reason
            if isinstance(e, LogUnverifiedError) and e.status in ("unavailable", "unanchored"):
                rt.unverified[mid] = reason
                log.error("mission %s not restored: %s", mid, e)
                continue
            log.warning("mission %s quarantined on restart: %s", mid, reason)
            if not any(ev.type == "MissionQuarantined" for ev in rt.store.for_mission(mid)):
                try:
                    rt.store.append("MissionQuarantined", mid, {"reason": reason[:300]})
                except LogIntegrityError as refused:          # the log refuses writes: the quarantine stands, in memory and in the log line above
                    log.error("mission %s: the quarantine could not be recorded: %s", mid, refused)
    if failed and strict:
        raise RehydrateFailed("; ".join(failed))
    return restored


def install_integrity_handler(app) -> None:
    """A refusal because the log cannot be proven answers 409 with the reason, not a bare 500."""
    from fastapi.responses import JSONResponse  # noqa: PLC0415

    async def refused(_request, exc):
        return JSONResponse(status_code=409, content={"detail": str(exc)})
    app.add_exception_handler(LogIntegrityError, refused)


def mount(app, runtime: MissionRuntime | None = None, service_resume=None, *, followups=None) -> MissionRuntime:
    from .control_auth import validate_config
    validate_config()                      # fail at startup on duplicate / colliding tokens
    rt = runtime or build_pilot_runtime(service_resume=service_resume)
    rehydrate_in_flight(rt)                # in-flight missions survive a restart (approve / GET work again)
    install_integrity_handler(app)
    app.include_router(build_router(rt))
    app.include_router(build_capabilities_router(rt))
    app.include_router(build_cockpit_router(rt))   # P6: /inbox + /cockpit
    if getattr(rt, "authority", None) is not None:  # direct-action authorizations need an envelope to evaluate against
        from .action_auth import build_action_router
        app.include_router(build_action_router(rt))
    if followups is not None:
        app.include_router(followups.router())
    return rt


def build_mission_app(*, followups=None):
    from fastapi import FastAPI
    app = FastAPI(title="Mission Runtime")
    mount(app, followups=followups)
    return app
