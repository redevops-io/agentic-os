"""Execution profile: whether authority enforcement is an invariant or an explicit local convenience.

* ``production``  - durable authority store, guard and ledger are REQUIRED; startup fails if any is missing, and
                    every node is checked against the owner's envelope (no envelope = no autonomous action).
* ``development`` - local mode: durable authority is not required. The mission runtime still enforces an owner's envelope when a
                    mission has one, and refuses side effects when it has none unless the runtime was given an explicit, named
                    ``AuthorityTestPolicy`` (see ``authority_policy.py``). There is no ambient "development allows" default.
* ``test``        - injected guards and deterministic clocks; durability is not required.

Selected by ``AGENTIC_OS_PROFILE``. ``AGENTIC_OS_REQUIRE_AUTHORITY=1`` is kept as an alias for ``production``.
Any other value is an error rather than a guess.

When neither is set, what happens depends on how the code is running:

* A **packaged build** (``AGENTIC_OS_PACKAGED=1``: the frozen desktop sidecar and every shipped image set it) refuses to start. The desktop
  sidecar never gets that far: ``agentic_os.desktop_profile`` selects ``production`` with durable stores in the per-user state directory
  before anything else runs, so a missing setting never leaves the production requirements off.
* A source checkout (a developer's shell, a test run) runs as ``development`` and says so once on the log.
"""
from __future__ import annotations

import logging
import os

PRODUCTION, DEVELOPMENT, TEST = "production", "development", "test"
PROFILES = (PRODUCTION, DEVELOPMENT, TEST)
ENV_PROFILE = "AGENTIC_OS_PROFILE"
ENV_PACKAGED = "AGENTIC_OS_PACKAGED"


def packaged() -> bool:
    """A shipped build (frozen sidecar, container image), as opposed to a source checkout. Set by the build, not by the person running it."""
    return os.environ.get(ENV_PACKAGED, "").strip().lower() in ("1", "true", "yes", "on")


_log = logging.getLogger("agentic_os.profile")
_warned = False


class ProfileError(RuntimeError):
    pass


def profile() -> str:
    global _warned
    raw = os.environ.get(ENV_PROFILE, "").strip().lower()
    if raw:
        if raw not in PROFILES:
            raise ProfileError(f"{ENV_PROFILE}={raw!r} is not one of {PROFILES}")
        return raw
    if os.environ.get("AGENTIC_OS_REQUIRE_AUTHORITY", "").strip().lower() in ("1", "true", "yes", "on"):
        return PRODUCTION
    if packaged():
        raise ProfileError(f"{ENV_PROFILE} is not set in a packaged deployment (a packaged build). Set {ENV_PROFILE}=production (with AGENTIC_OS_AUTHORITY_DB and "
                           f"AGENTIC_OS_REPLAY_DB on durable storage) for anything that acts on real systems, or {ENV_PROFILE}=development to "
                           "state that this is an evaluation without the production requirements. It is never assumed.")
    if not _warned:
        _warned = True
        _log.warning("%s is not set: running as 'development' - the production requirements (durable authority store, operator "
                     "authorization, replay protection) are NOT enforced; the mission runtime still refuses side effects without an "
                     "envelope or an explicit test policy. "
                     "Set %s=production (and AGENTIC_OS_AUTHORITY_DB) for any deployment that acts on real systems.",
                     ENV_PROFILE, ENV_PROFILE)
    return DEVELOPMENT


def is_production() -> bool:
    return profile() == PRODUCTION


_announced: set = set()


def announce(where: str, guard=None) -> None:
    """One startup line per component with the effective posture, so a deployment that is accidentally in
    development is visible in the logs of every service that makes the decision."""
    if where in _announced:
        return
    _announced.add(where)
    st = status(guard)
    _log.log(logging.INFO if st["ok"] else logging.WARNING, "security profile for %s: %s%s", where, st["profile"],
             "" if st["ok"] else " (" + "; ".join(st["warnings"]) + ")")


def assert_authority(guard, *, where: str) -> None:
    """Fail startup (or the call) in production unless a durable guard is wired. Never raises otherwise."""
    announce(where, guard)
    if profile() == PRODUCTION and (guard is None or not getattr(guard, "durable", False)):
        raise ProfileError(f"{where}: {ENV_PROFILE}=production requires a durable authority store, guard and ledger, and "
                           f"{_authority_gap(guard)}; refusing to run without enforceable authority")


def _authority_gap(guard) -> str:
    """What is actually missing, so the refusal never tells an operator to set a variable that is already set."""
    if guard is not None:
        return f"the authority guard it was given ({type(guard).__name__}) is not durable"
    if not os.environ.get("AGENTIC_OS_AUTHORITY_DB", "").strip():
        return "AGENTIC_OS_AUTHORITY_DB is not set (set it to a file on durable storage)"
    return ("AGENTIC_OS_AUTHORITY_DB is set but no authority guard was passed to this component "
            "(the code that builds it did not wire the guard)")


def missing_durable_stores(env=None) -> list:
    """The durable-store variables the production profile needs that are not set, in a fixed order."""
    e = os.environ if env is None else env
    return [v for v in ("AGENTIC_OS_AUTHORITY_DB", "AGENTIC_OS_REPLAY_DB") if not (e.get(v, "") or "").strip()]


def status(guard=None, *, replay_durable: "bool | None" = None) -> dict:
    """The effective security posture, for startup logs, readiness checks and Edge Sentinel: a deployment that is
    accidentally in development mode must be visible, not inferred."""
    prof = profile()
    explicit = bool(os.environ.get(ENV_PROFILE, "").strip()) or os.environ.get(
        "AGENTIC_OS_REQUIRE_AUTHORITY", "").strip().lower() in ("1", "true", "yes", "on")
    warnings = []
    if prof != PRODUCTION:
        warnings.append(f"profile is '{prof}': the production requirements (durable authority, operator authorization) are not enforced")
    if not explicit:
        warnings.append(f"{ENV_PROFILE} is not set (defaulted to development)")
    if guard is not None and not getattr(guard, "durable", False):
        warnings.append("authority guard is not durable")
    if replay_durable is False:
        warnings.append("approval/authorization replay protection is per-process")
    proxy = egress_proxy()
    advisories = []                       # reported, but they do not flip `ok`: the network may constrain egress another way
    if prof == PRODUCTION and not proxy:
        advisories.append("no egress proxy configured (HTTPS_PROXY): outbound connections from this process are only "
                          "constrained if the network itself blocks them (see deploy/apps/compose.egress.yml)")
    return {"profile": prof, "explicit": explicit, "authority_configured": guard is not None,
            "egress_proxy_configured": bool(proxy),
            "authority_durable": bool(guard is not None and getattr(guard, "durable", False)),
            "replay_durable": replay_durable, "ok": prof == PRODUCTION and not warnings, "warnings": warnings, "advisories": advisories}


def egress_proxy(env=None) -> str:
    """The configured outbound proxy host (credentials, if any, are never returned), else ''."""
    e = os.environ if env is None else env
    raw = (e.get("HTTPS_PROXY") or e.get("https_proxy") or "").strip()
    if not raw:
        return ""
    from urllib.parse import urlsplit
    u = urlsplit(raw if "://" in raw else "//" + raw)
    return f"{u.hostname or ''}:{u.port}" if u.port else (u.hostname or "")


def check_environment(env=None, *, require_egress: bool = False) -> list:
    """Problems that would make the PRODUCTION profile unsafe or unable to start. Pure (reads only `env`), so a deployment
    pipeline can run it before rollout. Returns [] when everything production needs is present."""
    e = os.environ if env is None else env
    problems = []

    def dir_writable(path: str) -> bool:
        d = os.path.dirname(os.path.abspath(path)) or "."
        return os.path.isdir(d) and os.access(d, os.W_OK)

    if (e.get(ENV_PROFILE, "") or "").strip().lower() != PRODUCTION:
        problems.append(f"{ENV_PROFILE} is not set to 'production'")
    for var, what in (("AGENTIC_OS_AUTHORITY_DB", "durable authority store and usage ledger"),
                      ("AGENTIC_OS_REPLAY_DB", "durable approval/authorization replay protection")):
        v = (e.get(var, "") or "").strip()
        if not v:
            problems.append(f"{var} is not set ({what})")
        elif not dir_writable(v):
            problems.append(f"{var}={v!r}: its directory does not exist or is not writable")
    if env is None:                             # this process: the stored value, else the environment variable
        from agentic_os.secrets.bootstrap import managed_secret  # noqa: PLC0415
        secret = managed_secret("AGENTIC_OS_APPROVAL_SECRET")
    else:
        secret = (e.get("AGENTIC_OS_APPROVAL_SECRET", "") or "")
    if len(secret) < 32:
        problems.append("AGENTIC_OS_APPROVAL_SECRET is missing or shorter than 32 characters (signs approvals and authorizations)")
    if not ((e.get("AGENTIC_OS_CONTROL_TOKEN", "") or "").strip() or (e.get("AGENTIC_OS_TENANT_TOKENS", "") or "").strip()):
        problems.append("no AGENTIC_OS_CONTROL_TOKEN or AGENTIC_OS_TENANT_TOKENS: operator /invoke would be disabled")
    if (e.get("AGENTIC_OS_OPERATOR_ALLOW_ANONYMOUS", "") or "").strip() == "1":
        problems.append("AGENTIC_OS_OPERATOR_ALLOW_ANONYMOUS=1 must not be set in production")
    if require_egress and not egress_proxy(e):
        problems.append("no egress proxy configured: set HTTPS_PROXY to the allowlist proxy (deploy/egress) and run the "
                        "workload on an internal network (deploy/apps/compose.egress.yml or deploy/k8s/networkpolicy-egress.yaml)")
    return problems


def main(argv=None) -> int:
    """`python -m agentic_os.mission.profile [--require-production]` prints the effective posture; with
    --require-production it exits 1 (and lists why) unless every production requirement is met. Run it in the
    deployment pipeline and as a container health/preflight step."""
    import argparse
    import json
    ap = argparse.ArgumentParser(prog="agentic_os.mission.profile")
    ap.add_argument("--require-production", action="store_true")
    ap.add_argument("--require-egress", action="store_true",
                    help="with --require-production: also require an egress proxy to be configured")
    a = ap.parse_args(argv)
    out = {"posture": status()}
    if a.require_production:
        out["problems"] = check_environment(require_egress=a.require_egress)
    print(json.dumps(out, indent=2))
    return 1 if a.require_production and out["problems"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
