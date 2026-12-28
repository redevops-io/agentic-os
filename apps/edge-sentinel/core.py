"""edge-sentinel core — the pure CrowdSec client + agentic actions.

No web framework, no context-runtime: just stdlib (subprocess for `cscli`) + httpx against
a real CrowdSec core. This is the layer the FastAPI app renders from AND the Mission Runtime
operator invokes, so the capability handlers can be tested against a fake CrowdSec LAPI
without booting the whole SOC console.

Two read paths (mapped from billing → edge-sentinel):
  * decisions: GET /v1/decisions on the LAPI using the bouncer X-Api-Key (httpx).
  * alerts:    `cscli alerts list -o json` shelled out via docker exec (LAPI alert auth
               needs a machine login; cscli is the simplest reliable path).

Write path (the SENSITIVE action): `block_ip` POSTs a ban decision to the LAPI; its
compensating action (saga undo) is `unblock_ip` (DELETE the decision). `triage(blurb=...)`
takes an optional narration callback — the LLM blurb lives in `app.py` (context-runtime),
keeping this module dependency-light and deterministic.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

import ipaddress

import httpx

from agentic_os._platform.child_env import child_environment

from . import ipguard
from . import secret_files as _secret_files
from agentic_os.app_kit.app_env import app_settings

# ── config (env; seed.py writes agents/edge-sentinel/.env) ───────────────────
# The app's own settings file (seed.py writes it), read without exporting its credentials: they stay in this
# process's memory for this app's code (SETTINGS.get); other settings are set in os.environ when it lacks them
# (agentic_os.app_kit.app_env).
_ENV_FILE = Path(__file__).resolve().parent / ".env"
SETTINGS = app_settings(_ENV_FILE.parent)

_secret_files.load_file_secrets()        # NAME_FILE -> NAME (Docker/Kubernetes secrets)

CROWDSEC_LAPI_URL = SETTINGS.get("CROWDSEC_LAPI_URL", "http://localhost:8086").rstrip("/")
CROWDSEC_BOUNCER_KEY = SETTINGS.get("CROWDSEC_BOUNCER_KEY", "")
# Optional WATCHER (machine) login on the LAPI. With it the alert feed is read and bans are written over the LAPI
# (no docker); without it the alert feed uses `cscli` through docker exec and bans use the bouncer key as before.
CROWDSEC_MACHINE_ID = os.environ.get("CROWDSEC_MACHINE_ID", "")
CROWDSEC_MACHINE_PASSWORD = SETTINGS.get("CROWDSEC_MACHINE_PASSWORD", "")
CROWDSEC_CONTAINER = os.environ.get("CROWDSEC_CONTAINER", "agentic-cores-crowdsec-1")
CROWDSEC_FRONT_URL = SETTINGS.get("CROWDSEC_FRONT_URL", "http://localhost:8086").rstrip("/")
# How to invoke docker for `cscli` (alerts). P9: the request path never calls sudo — an interactive
# `Password:` prompt inside an HTTP handler hangs the worker and turns a page view into a privileged
# action. The default is plain `docker`: on a host, give the service user docker access; inside a
# container the operator provides docker access without the raw socket (README, "Docker access").
# If an operator truly needs an escalation wrapper, they set DOCKER_CMD themselves; _docker_cmd keeps
# any `sudo` in it strictly non-interactive (-n), so it can only ever fail fast, never prompt.
DOCKER_CMD = os.environ.get("DOCKER_CMD", "docker").split()

# The organisation name the operator sets for this deployment (SENTINEL_TENANT, 80 characters at most). There is no default:
# an unset name shows nothing rather than a fictional company.
TENANT = os.environ.get("SENTINEL_TENANT", "").strip()[:80]
SUBTITLE = "Network security & systems, triaged and explained by an agent — on a real CrowdSec core, with a human in the loop before any block."


# ── CrowdSec clients ─────────────────────────────────────────────────────────
def _headers() -> dict:
    return {"X-Api-Key": CROWDSEC_BOUNCER_KEY, "Content-Type": "application/json"}


def _docker_cmd() -> list[str]:
    """The docker invocation for this process, never interactive. If an operator configured a `sudo`
    wrapper anyway, it is forced to `-n` (non-interactive): sudo then fails immediately instead of
    printing `Password:` into a request handler and hanging the worker waiting for input nobody can give."""
    cmd = list(DOCKER_CMD)
    if cmd and cmd[0] == "sudo" and "-n" not in cmd and "--non-interactive" not in cmd:
        cmd.insert(1, "-n")
    return cmd


#: what the docker CLI needs from this process to reach the daemon (which daemon, and the TLS material for a remote
#: one), passed by name; nothing else of the environment reaches it
_DOCKER_NAMES = ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY")


_SSH_ENDPOINT_CACHE: dict = {}


def _docker_endpoint_is_ssh(extra: dict) -> bool:
    """Whether the docker CLI reaches its daemon over ssh: DOCKER_HOST=ssh://..., or a context (DOCKER_CONTEXT, else the
    one selected with `docker context use`) whose docker endpoint is an ssh:// address. Asked once per setting."""
    host = os.environ.get("DOCKER_HOST", "")
    if host:
        return host.startswith("ssh://")
    key = (os.environ.get("DOCKER_CONTEXT", ""), os.environ.get("DOCKER_CONFIG", ""))
    if key in _SSH_ENDPOINT_CACHE:
        return _SSH_ENDPOINT_CACHE[key]
    env = child_environment(extra=extra)
    docker = _docker_cmd()
    result = False
    try:
        context = key[0] or subprocess.run([*docker, "context", "show"], text=True, capture_output=True, timeout=5,
                                           env=env).stdout.strip()
        if context and context != "default":
            out = subprocess.run([*docker, "context", "inspect", context, "--format", "{{.Endpoints.docker.Host}}"],
                                 text=True, capture_output=True, timeout=5, env=env)
            result = out.returncode == 0 and out.stdout.strip().startswith("ssh://")
    except (OSError, subprocess.SubprocessError):
        result = False
    _SSH_ENDPOINT_CACHE[key] = result
    return result


def _docker_environment() -> dict:
    extra = {n: os.environ[n] for n in _DOCKER_NAMES if os.environ.get(n)}
    # docker over ssh (DOCKER_HOST=ssh://..., or a context whose endpoint is ssh://) authenticates with the user's ssh
    # agent: its socket is passed to this one launch by name, and only then
    if os.environ.get("SSH_AUTH_SOCK") and _docker_endpoint_is_ssh(extra):
        extra["SSH_AUTH_SOCK"] = os.environ["SSH_AUTH_SOCK"]
    return child_environment(extra=extra)


def _cscli(args: list[str]) -> tuple[int, str, str]:
    """Run `cscli <args>` inside the CrowdSec container. Plain `docker` by default (P9): the request
    path never invokes sudo, and an operator-supplied escalation is enforced non-interactive."""
    cmd = [*_docker_cmd(), "exec", CROWDSEC_CONTAINER, "cscli", *args]
    try:
        p = subprocess.run(cmd, text=True, capture_output=True, timeout=20, env=_docker_environment())
        return p.returncode, p.stdout, p.stderr
    except Exception as e:  # noqa: BLE001
        return 1, "", str(e)


def watcher_configured() -> bool:
    """True when a machine (watcher) login is configured: alerts are then read, and bans written, over the LAPI."""
    return bool(CROWDSEC_MACHINE_ID and CROWDSEC_MACHINE_PASSWORD)


_JWT: dict = {"token": "", "exp": 0.0}
_JWT_LOCK = threading.Lock()


def _watcher_login(client: "httpx.Client") -> str:
    """JWT for the configured machine login (cached until shortly before it expires). Raises on failure; the message
    never contains the password."""
    with _JWT_LOCK:
        if _JWT["token"] and time.time() < _JWT["exp"] - 60:
            return _JWT["token"]
        r = client.post(f"{CROWDSEC_LAPI_URL}/v1/watchers/login",
                        json={"machine_id": CROWDSEC_MACHINE_ID, "password": CROWDSEC_MACHINE_PASSWORD})
        if r.status_code != 200:
            raise RuntimeError(f"watcher login refused (HTTP {r.status_code})")
        body = r.json()
        _JWT["token"] = str(body.get("token") or "")
        try:
            _JWT["exp"] = _dt.datetime.fromisoformat(str(body.get("expire", "")).replace("Z", "+00:00")).timestamp()
        except ValueError:
            _JWT["exp"] = time.time() + 600
        if not _JWT["token"]:
            raise RuntimeError("watcher login returned no token")
        return _JWT["token"]


def _watcher_request(method: str, path: str, **kw) -> "httpx.Response":
    """One authenticated LAPI request as the watcher; a 401 forces one fresh login and a single retry."""
    with httpx.Client(timeout=10.0) as client:
        for attempt in (0, 1):
            tok = _watcher_login(client)
            r = client.request(method, f"{CROWDSEC_LAPI_URL}{path}", headers={"Authorization": f"Bearer {tok}"}, **kw)
            if r.status_code != 401 or attempt == 1:
                return r
            with _JWT_LOCK:
                _JWT.update(token="", exp=0.0)
        return r


def _lapi_ban_alert(decision: dict) -> dict:
    """The alert CrowdSec expects for a manual ban (the shape `cscli decisions add` posts)."""
    now = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"scenario": decision["scenario"], "scenario_hash": "", "scenario_version": "", "message": decision["scenario"],
            "events_count": 1, "start_at": now, "stop_at": now, "capacity": 0, "leakspeed": "0", "simulated": False,
            "events": [], "source": {"scope": decision["scope"], "value": decision["value"]},
            "decisions": [{**decision, "start_at": now, "stop_at": now, "simulated": False}]}


def crowdsec_connected() -> bool:
    """True iff the LAPI answers (any HTTP status means the service is up)."""
    try:
        r = httpx.get(f"{CROWDSEC_LAPI_URL}/health", timeout=3.0)
        # CrowdSec LAPI has no public /health; a TCP+HTTP response (even 404) is "up".
        return r.status_code < 500
    except Exception:
        try:
            r = httpx.get(f"{CROWDSEC_LAPI_URL}/", timeout=3.0)
            return r.status_code < 500
        except Exception:
            return False


_TLS = threading.local()    # the status and finish time of the read this THREAD just made (module globals are shared by requests)


def _set_status(store: dict, source: str, *, ok: bool, note: str) -> None:
    """Record a source's read status in the shared store (health) AND for the calling thread with the time this read
    finished, so a request never reports another request's result or the finish time of a different source."""
    store.update(ok=ok, note=note)
    setattr(_TLS, f"{source}_status", {"ok": ok, "note": note})
    setattr(_TLS, f"{source}_at", _dt.datetime.now(_dt.timezone.utc))


def _own_read(source: str):
    st = getattr(_TLS, f"{source}_status", None)
    if st is None:                                      # the fetch function did not record one (e.g. replaced in a test)
        return {"ok": True, "note": "", "at": _dt.datetime.now(_dt.timezone.utc)}
    return {**st, "at": getattr(_TLS, f"{source}_at", None)}


_DECISIONS_STATUS: dict = {"ok": False, "note": "not read yet"}


def decisions_status() -> dict:
    """Why the decisions read did (not) work: {ok, note}. Never contains credentials."""
    return dict(_DECISIONS_STATUS)


def fetch_decisions() -> list[dict]:
    """Active decisions via the LAPI bouncer endpoint (GET /v1/decisions). Returns [] on any failure and records why in
    :func:`decisions_status`, so an empty list from a failed read is never mistaken for 'CrowdSec holds no decisions'."""
    if not CROWDSEC_BOUNCER_KEY:
        _set_status(_DECISIONS_STATUS, "decisions", ok=False, note="CrowdSec bouncer key not configured")
        return []
    try:
        r = httpx.get(
            f"{CROWDSEC_LAPI_URL}/v1/decisions",
            headers={"X-Api-Key": CROWDSEC_BOUNCER_KEY},
            timeout=8.0,
        )
    except Exception as e:  # noqa: BLE001
        _set_status(_DECISIONS_STATUS, "decisions", ok=False, note=f"LAPI request failed ({type(e).__name__})")
        return []
    if r.status_code != 200:
        _set_status(_DECISIONS_STATUS, "decisions", ok=False, note=f"LAPI decisions HTTP {r.status_code}")
        return []
    try:
        data = r.json()
    except Exception:  # noqa: BLE001
        _set_status(_DECISIONS_STATUS, "decisions", ok=False, note="LAPI decisions: malformed response")
        return []
    if data is None:                                   # CrowdSec answers `null` for "no decisions"
        data = []
    if not isinstance(data, list):
        _set_status(_DECISIONS_STATUS, "decisions", ok=False, note="LAPI decisions: unexpected response")
        return []
    _set_status(_DECISIONS_STATUS, "decisions", ok=True, note="")
    return data


_ALERTS_STATUS: dict = {"ok": False, "note": "not read yet"}


def alerts_status() -> dict:
    """Why the alerts read did (not) work: {ok, note}."""
    return dict(_ALERTS_STATUS)


def fetch_alerts() -> list[dict]:
    """Recent alerts via `cscli alerts list -o json` (docker exec). Returns [] on any failure and records why in
    :func:`alerts_status`, so an empty list from a failed read is never mistaken for 'no alerts'."""
    if watcher_configured():
        return _fetch_alerts_lapi()
    rc, out, _err = _cscli(["alerts", "list", "-o", "json"])
    if rc != 0:
        _set_status(_ALERTS_STATUS, "alerts", ok=False, note=f"cscli failed (exit {rc})")
        return []
    if not out.strip():
        _set_status(_ALERTS_STATUS, "alerts", ok=False, note="cscli printed nothing")
        return []
    try:
        data = json.loads(out)
    except Exception:  # noqa: BLE001
        _set_status(_ALERTS_STATUS, "alerts", ok=False, note="cscli output is not JSON")
        return []
    if data is None:                                   # cscli prints `null` for "no alerts"
        data = []
    if not isinstance(data, list):
        _set_status(_ALERTS_STATUS, "alerts", ok=False, note="cscli output has an unexpected shape")
        return []
    _set_status(_ALERTS_STATUS, "alerts", ok=True, note="")
    return data


def _fetch_alerts_lapi() -> list[dict]:
    """Recent alerts over the LAPI as the watcher (GET /v1/alerts): the same JSON as `cscli alerts list -o json`, with no docker access."""
    try:
        r = _watcher_request("GET", "/v1/alerts", params={"limit": 50})
    except Exception as e:  # noqa: BLE001
        _set_status(_ALERTS_STATUS, "alerts", ok=False, note=f"LAPI alerts request failed ({type(e).__name__})")
        return []
    if r.status_code != 200:
        _set_status(_ALERTS_STATUS, "alerts", ok=False, note=f"LAPI alerts HTTP {r.status_code}")
        return []
    try:
        data = r.json()
    except Exception:  # noqa: BLE001
        _set_status(_ALERTS_STATUS, "alerts", ok=False, note="LAPI alerts: malformed response")
        return []
    if data is None:                                   # CrowdSec answers `null` for "no alerts"
        data = []
    if not isinstance(data, list):
        _set_status(_ALERTS_STATUS, "alerts", ok=False, note="LAPI alerts: unexpected response")
        return []
    _set_status(_ALERTS_STATUS, "alerts", ok=True, note="")
    return data


def read_decisions() -> tuple[list[dict], dict]:
    """(data, status) of one decisions read. The status is this call's own (thread-local) and carries the read's finish
    time under "at"; it is never another request's result."""
    _TLS.decisions_status = None
    data = fetch_decisions()
    return data, _own_read("decisions")


def read_alerts() -> tuple[list[dict], dict]:
    """(data, status) of one alerts read; see :func:`read_decisions`."""
    _TLS.alerts_status = None
    data = fetch_alerts()
    return data, _own_read("alerts")


# ── pure display helpers ─────────────────────────────────────────────────────
def _severity(scenario: str) -> str:
    """Map a scenario / reason string to a SOC severity bucket."""
    s = (scenario or "").lower()
    if any(k in s for k in ("bruteforce", "brute", "-bf", "credential", "exploit", "rce", "malware", "c2")):
        return "critical"
    if any(k in s for k in ("probing", "probe", "traversal", "injection", "http-", "web")):
        return "high"
    if any(k in s for k in ("scan", "nmap", "port")):
        return "medium"
    return "low"


def _short_scenario(scenario: str) -> str:
    """Pull the crowdsecurity/<name> token when present, else the raw text."""
    if not scenario:
        return "—"
    for tok in scenario.replace("(", " ").replace(")", " ").split():
        if "/" in tok:
            return tok
    return scenario


def _ago(iso: str) -> str:
    if not iso:
        return "—"
    try:
        from datetime import datetime, timezone

        t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        secs = (datetime.now(timezone.utc) - t).total_seconds()
        if secs < 60:
            return f"{int(secs)}s ago"
        if secs < 3600:
            return f"{int(secs // 60)}m ago"
        if secs < 86400:
            return f"{int(secs // 3600)}h ago"
        return f"{int(secs // 86400)}d ago"
    except Exception:
        return iso[:16].replace("T", " ")


def _alert_origin(alert: dict) -> str:
    """Origin of the first decision attached to an alert (CrowdSec: 'crowdsec' for an engine detection, 'cscli' for an
    entry added by hand), or '' when the alert carries none."""
    ds = alert.get("decisions") if isinstance(alert, dict) else None
    first = ds[0] if isinstance(ds, list) and ds and isinstance(ds[0], dict) else {}
    return str(first.get("origin") or "")


# ── live data + KPIs (cached briefly) ────────────────────────────────────────
_CACHE: dict = {"ts": 0.0, "data": None}
_CACHE_TTL = 10.0  # seconds — keep the dashboard snappy without hammering CrowdSec


def fetch_activity(force: bool = False) -> dict:
    """Pull REAL CrowdSec data and compute the SOC KPIs the dashboard renders."""
    now = time.time()
    if not force and _CACHE["data"] is not None and now - _CACHE["ts"] < _CACHE_TTL:
        return _CACHE["data"]

    connected = crowdsec_connected()
    not_read = {"ok": False, "note": "CrowdSec unreachable"}
    if connected:
        decisions, d_status = read_decisions()
        alerts, a_status = read_alerts()
    else:
        decisions, alerts, d_status, a_status = [], [], dict(not_read), dict(not_read)
    d_at, a_at = d_status.pop("at", None), a_status.pop("at", None)       # each source's OWN read time

    # --- decisions table (active bans) ---
    decision_rows = []
    for d in decisions:
        scenario = d.get("scenario", "")
        decision_rows.append({
            "value": d.get("value", "—"),
            "scope": d.get("scope", "Ip"),
            "scenario": _short_scenario(scenario),
            "scenario_full": scenario,
            "type": (d.get("type") or "ban").upper(),
            "duration": (d.get("duration") or "").split(".")[0],
            "origin": d.get("origin", "—"),
            "severity": _severity(scenario),
        })
    decision_rows.sort(key=lambda r: {"critical": 0, "high": 1, "medium": 2, "low": 3}[r["severity"]])

    # --- alert feed (newest first) ---
    alert_rows = []
    for a in alerts:
        scenario = a.get("scenario", "")
        src = a.get("source") or {}
        alert_rows.append({
            "scenario": _short_scenario(scenario),
            "scenario_full": scenario,
            "source": src.get("value") or src.get("ip") or "—",
            "scope": src.get("scope", "Ip"),
            "events": a.get("events_count", 0),
            "created_at": a.get("created_at", ""),
            "ago": _ago(a.get("created_at", "")),
            "severity": _severity(scenario),
            "origin": _alert_origin(a),
        })
    alert_rows.sort(key=lambda r: r["created_at"], reverse=True)

    # --- KPIs straight from the live data ---
    active_bans = len([d for d in decisions if (d.get("type") or "ban") == "ban"])

    from datetime import datetime, timezone, timedelta
    def _fmt(dt) -> str:
        return dt.strftime("%Y-%m-%d %H:%M:%S UTC") if dt else ""
    both_ok = d_status["ok"] and a_status["ok"] and d_at and a_at
    last_dt = max(d_at, a_at) if both_ok else None

    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    def _within_24h(iso: str) -> bool:
        try:
            return datetime.fromisoformat(iso.replace("Z", "+00:00")) >= cutoff
        except Exception:
            return True  # if unparseable, count it rather than hide it

    alerts_24h = len([a for a in alerts if _within_24h(a.get("created_at", ""))])

    # top scenarios by count across alerts
    scenario_counts: dict[str, int] = {}
    for a in alerts:
        key = _short_scenario(a.get("scenario", ""))
        scenario_counts[key] = scenario_counts.get(key, 0) + 1
    top_scenarios = sorted(scenario_counts.items(), key=lambda kv: kv[1], reverse=True)

    unique_sources = len({(d.get("value") or "") for d in decisions if d.get("value")})

    last_event = alert_rows[0]["ago"] if alert_rows else "—"

    # threat banner state: any active blocking decision = active threat handled
    has_threat = active_bans > 0

    # scenario bars (% of total alerts) for the SOC "blocked by category" meter
    total_alerts = max(sum(scenario_counts.values()), 1)
    bar_items = [
        {"label": k, "pct": int(round(100 * v / total_alerts)), "count": v}
        for k, v in top_scenarios[:5]
    ]

    data = {
        "tenant": TENANT,
        "core": "crowdsec",
        "connected": connected,
        # read_at is set only when BOTH sources were read; each source also has its own stamp and status
        "read_at": _fmt(last_dt),
        "read_at_iso": last_dt.isoformat(timespec="seconds") if last_dt else "",
        "decisions_read_at": _fmt(d_at) if d_status["ok"] else "",
        "alerts_read_at": _fmt(a_at) if a_status["ok"] else "",
        "decisions_status": d_status,
        "front_url": CROWDSEC_FRONT_URL,
        "has_threat": has_threat,
        "kpis": [
            {"label": "Active decisions", "value": (str(active_bans) if d_status["ok"] else "not read"),
             "note": ("bans held in CrowdSec (not proof that a bouncer enforces them)" if d_status["ok"] else d_status["note"])},
            {"label": "Alerts (24h)", "value": (str(alerts_24h) if a_status["ok"] else "not read"),
             "note": (f"{len(alerts)} total in store" if a_status["ok"] else a_status["note"])},
            {"label": "Source IPs", "value": (str(unique_sources) if d_status["ok"] else "not read"),
             "note": ("unique sources in active decisions" if d_status["ok"] else d_status["note"])},
            {"label": "Last event", "value": (last_event if a_status["ok"] else "not read"), "note": top_scenarios[0][0] if top_scenarios else "—"},
        ],
        "alerts_status": a_status,
        "decisions": decision_rows,
        "alerts": alert_rows,
        "top_scenarios": [{"scenario": k, "count": v} for k, v in top_scenarios],
        "bars": bar_items,
        "counts": {"decisions": len(decisions), "alerts": len(alerts), "sources": unique_sources},
    }
    _CACHE.update(ts=now, data=data)
    return data


# ── agentic actions (deterministic CrowdSec core work) ───────────────────────
def _parse_ip(raw) -> "str | None":
    """Canonical IP string, or None for anything that is not a single IPv4/IPv6 address (CIDRs, junk)."""
    import ipaddress  # noqa: PLC0415
    try:
        return str(ipaddress.ip_address((raw or "").strip()))
    except (ValueError, AttributeError):
        return None


def preflight_block(body: dict, operator_ip=None) -> "tuple[ipguard.BlockTarget | None, str, str, dict | None]":
    """Validate a ban request: (target, duration, reason, None) when acceptable, else (None, "", "", error result)."""
    body = body or {}
    raw = body.get("ip")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, "", "", {"status": "error", "action": "block_ip", "ip_blocked": False, "error": "missing 'ip'"}
    try:
        target = ipguard.check_target(raw, service_urls=(CROWDSEC_LAPI_URL, CROWDSEC_FRONT_URL),
                                      operator_ip=operator_ip)
    except ipguard.BlockRefused as e:
        return None, "", "", {"status": "error", "action": "block_ip", "refused": True, "refusal": e.code,
                              "ip_blocked": False, "enforced": False,
                              "error": (f"invalid 'ip': {e.reason}" if e.code in ("malformed", "too_wide") else f"refused: {e.reason}")}
    duration, derr = ipguard.parse_duration(body.get("duration"))
    if derr:
        return None, "", "", {"status": "error", "action": "block_ip", "ip": target.value, "ip_blocked": False,
                              "enforced": False, "error": derr}
    return target, duration, ipguard.clean_reason(body.get("reason")), None


def block_ip(body: dict) -> dict:
    """Add a ban decision at the CrowdSec edge — the SENSITIVE, side-effecting write.

    POST /v1/decisions on the LAPI enforces the ban. Gated in the operator
    (approval_required=True), so the Mission Runtime parks it as a HumanTask before
    execution; its compensating action (saga undo) is `unblock_ip`.
    """
    target, duration, reason, refusal = preflight_block(body)
    if refusal:
        return refusal
    ip = target.value
    decision = {
        "type": "ban", "scope": target.scope, "value": ip,
        "duration": duration, "origin": "cscli", "scenario": reason,
    }
    status_code = None
    verified = False
    read_back = None
    err = None
    try:
        with httpx.Client(timeout=10.0) as client:
            if watcher_configured():
                # a real LAPI refuses POST /v1/decisions (405); a ban is written as an alert carrying the decision
                resp = _watcher_request("POST", "/v1/alerts", json=[_lapi_ban_alert(decision)])
            else:
                resp = client.post(
                    f"{CROWDSEC_LAPI_URL}/v1/decisions",
                    headers=_headers(),
                    json=[decision],
                )
            status_code = resp.status_code
            if status_code in (200, 201, 202):
                # Read-back: the POST status alone does not prove the ban is ACTIVE. Re-read the LAPI's
                # decisions for this IP and require a parsed-equal active ban before claiming it is enforced.
                verified, read_back = _ban_active(client, ip, target.scope)
    except Exception as e:  # noqa: BLE001 - LAPI unreachable / transport error: fail closed, nothing enforced
        err = f"{type(e).__name__}: {e}"
    posted = status_code in (200, 201, 202)
    fetch_activity(force=True)  # refresh the cache so the dashboard shows it immediately
    if err:
        summary = f"Failed to ban {ip}: LAPI unreachable ({err})."
    elif not posted:
        summary = f"Failed to ban {ip} (LAPI status {status_code})."
    elif not verified:
        summary = (f"LAPI accepted the ban for {ip} (status {status_code}) but the read-back did not find an "
                   f"active ban decision for it — NOT reporting it as enforced.")
    else:
        summary = f"Banned {ip} for {duration} via CrowdSec (POST /v1/decisions); read-back confirmed the active ban."
    return {
        "status": "done" if verified else "error",
        "action": "block_ip",
        "ip": ip,
        "duration": duration,
        "enforced": verified,
        "ip_blocked": verified,            # the capability's declared output: True ONLY when read back
        "lapi_status": status_code,
        "readback_decisions": read_back,
        "summary": summary,
        **({"error": err} if err else {}),
    }


def _ban_active(client, value: str, scope: str = "Ip") -> "tuple[bool, int | None]":
    """Read the LAPI decisions for ``value`` and report (is an active ban for exactly this target present, how many
    decisions were returned). Parsed equality, never substring. Any failure -> (False, None): the count is None
    exactly when the read-back itself failed, so callers can tell "no ban" from "could not check"."""
    try:
        r = client.get(f"{CROWDSEC_LAPI_URL}/v1/decisions", headers={"X-Api-Key": CROWDSEC_BOUNCER_KEY},
                       params={"range" if scope == "Range" else "ip": value})
        if getattr(r, "status_code", 200) != 200:
            return False, None
        rows = r.json() or []
        if not isinstance(rows, list):
            return False, None
    except Exception:  # noqa: BLE001
        return False, None

    def same(d) -> bool:
        if not (isinstance(d, dict) and (d.get("type") or "ban") == "ban"
                and str(d.get("scope") or "Ip").lower() == scope.lower()):
            return False
        try:
            return str(ipaddress.ip_network(str(d.get("value")).strip(), strict=False)) == \
                str(ipaddress.ip_network(value, strict=False))
        except ValueError:
            return False
    return any(same(d) for d in rows), len(rows)


def unblock_ip(body: dict) -> dict:
    """Compensating action (saga undo) for block_ip — lift the ban.

    DELETE /v1/decisions?ip=<ip> removes the active decision on the LAPI.
    """
    raw = (body or {}).get("ip")
    if not raw:
        return {"status": "error", "action": "unblock_ip", "error": "missing 'ip'"}
    ip = _parse_ip(raw if isinstance(raw, str) else "")
    if ip is None:
        return {"status": "error", "action": "unblock_ip", "error": "invalid 'ip': must be a single IPv4/IPv6 address"}
    status_code = None
    err = None
    try:
        with httpx.Client(timeout=10.0) as client:
            if watcher_configured():
                resp = _watcher_request("DELETE", "/v1/decisions", params={"ip": ip})
            else:
                resp = client.delete(
                    f"{CROWDSEC_LAPI_URL}/v1/decisions",
                    headers=_headers(),
                    params={"ip": ip},
                )
            status_code = resp.status_code
            still_banned, seen = (False, None)
            if status_code in (200, 204):
                still_banned, seen = _ban_active(client, ip)
    except Exception as e:  # noqa: BLE001 - LAPI unreachable / transport error: report, never raise
        err = f"{type(e).__name__}: {e}"
        still_banned, seen = False, None
    deleted = status_code in (200, 204) and not err
    unknown = deleted and seen is None            # the read-back itself failed: never claim success
    ok = deleted and not still_banned and not unknown
    if unknown:
        err = "unban not verified: the read-back of the LAPI decisions failed"
    fetch_activity(force=True)
    return {
        "status": "done" if ok else "error",
        "action": "unblock_ip",
        "ip": ip,
        "lifted": True if ok else (None if unknown else False),
        **({"error": err} if err else {}),
        "lapi_status": status_code,
        "summary": (
            f"Unbanned {ip} via CrowdSec (DELETE /v1/decisions)." if ok
            else (f"Could not verify that {ip} was unbanned (read-back failed)." if unknown
                  else f"Failed to unban {ip} (LAPI status {status_code}).")
        ),
    }


def triage(blurb: Callable[[str], str | None] | None = None) -> dict:
    """Summarize the current alerts/decisions (deterministic; LLM blurb optional).

    Read-only: reads live alerts + decisions and explains the posture. `blurb` is an
    optional narration callback (the LLM one-liner lives in app.py); the action itself is
    fully deterministic and works with blurb=None.
    """
    data = fetch_activity(force=True)
    decisions = data["decisions"]
    alerts = data["alerts"]
    by_sev: dict[str, int] = {}
    for a in alerts:
        by_sev[a["severity"]] = by_sev.get(a["severity"], 0) + 1
    top = data["top_scenarios"][:3]

    detail = "; ".join(f"{d['value']} ({d['scenario']}, {d['severity']})" for d in decisions[:6]) or "none"
    summary = (
        f"{len(decisions)} active decision(s), {len(alerts)} alert(s) in store. "
        f"Severity mix: " + ", ".join(f"{k}={v}" for k, v in sorted(by_sev.items())) + ". "
        f"Top scenarios: " + ", ".join(f"{s['scenario']}({s['count']})" for s in top) + "."
    )
    out = {
        "status": "done",
        "action": "triage",
        "active_decisions": len(decisions),
        "alerts": len(alerts),
        "severity_breakdown": by_sev,
        "top_scenarios": top,
        "decisions": [{"value": d["value"], "scenario": d["scenario"], "severity": d["severity"]}
                      for d in decisions[:200]],
        "summary": summary,
    }
    reasoning = blurb(
        "You are a SOC analyst agent for this organisation's network. In ONE sentence, "
        f"triage these active CrowdSec block decisions and recommend a next step: {detail}. "
        "Be concrete and professional. Final answer only, no preamble."
    ) if blurb else None
    if reasoning:
        out["reasoning"] = reasoning
    return out
