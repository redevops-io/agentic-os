"""``agentic-os authority``: the operator's commands for the owner's envelopes of the mission service.

Under ``AGENTIC_OS_PROFILE=production`` every step of a mission created over ``POST /missions`` is checked against the owner's envelope
stored under ``<tenant>:<principal id>``: ``<tenant>:requester:<tenant>`` for a tenant token, ``<tenant>:admin`` for the admin token (the
admin then names ``tenant`` in the request body). Without one nothing runs. These commands write and read that envelope in the store
the server uses (``AGENTIC_OS_AUTHORITY_DB``, or ``--db``), the same way ``agent_gateway.agent_tokens.record_authority`` writes an
agent's:

    agentic-os authority put-envelope --tenant acme --principal-id requester:acme \\
        --grant 'billing.*' --grant support.send_onboarding --usd 50 --max-actions 200 --days 30
    agentic-os authority list [--tenant acme]
    agentic-os authority revoke --tenant acme --principal-id requester:acme

The envelope holds exactly what the command states and nothing more: the capabilities named by ``--grant`` (no default, and a
pattern that matches every capability only with ``--all-capabilities``), each at the highest risk tier ``--max-tier`` (default 1), a
spend and an action ceiling that must be given, a lifetime in days that must be given (at most 366), no delegation and no children.
A pattern counts as matching every capability when it has no literal text before its first wildcard (``*.*``, ``[a-z]*``) or when it
matches every capability the mission service knows. A key that already has an envelope is refused unless ``--replace`` is given;
replacing says which version it replaces, and every version is kept for audit. ``revoke`` is permanent for that
key: a revoked key is refused by the server from then on and ``put-envelope`` refuses it too.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from typing import List, Optional

MAX_DAYS = 366
_TENANT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_PRINCIPAL = re.compile(r"^(admin|(requester|approver):[A-Za-z0-9][A-Za-z0-9._-]{0,63})$")


class EnvelopeRefused(ValueError):
    """The command would write an envelope that is not exactly and safely what the operator stated."""


def envelope_key(tenant: str, principal_id: str) -> str:
    """The key the mission runtime looks up for a mission created by this principal for this tenant (runtime._authority_key)."""
    return f"{tenant}:{principal_id}"


def _db(path: Optional[str]) -> str:
    p = (path or os.environ.get("AGENTIC_OS_AUTHORITY_DB", "") or "").strip()
    if not p:
        raise EnvelopeRefused("no authority store: set AGENTIC_OS_AUTHORITY_DB (as the server has it) or pass --db")
    if p == ":memory:":
        raise EnvelopeRefused("the authority store must be the server's file, not ':memory:'")
    d = os.path.dirname(os.path.abspath(p))
    if not os.path.isdir(d):
        raise EnvelopeRefused(f"the directory of the authority store does not exist: {d}")
    return p


def _check_identity(tenant: str, principal_id: str) -> None:
    if not _TENANT.match(tenant or ""):
        raise EnvelopeRefused("--tenant: letters, digits, '.', '_' or '-' (at most 64), starting with a letter or digit")
    if not _PRINCIPAL.match(principal_id or ""):
        raise EnvelopeRefused("--principal-id: 'admin', or 'requester:<tenant>' (the tenant token), as the server names the caller")
    role, _, of = principal_id.partition(":")
    if role == "approver":
        raise EnvelopeRefused("an approver credential cannot create missions: issue the envelope for requester:<tenant> or admin")
    if of and of != tenant:
        raise EnvelopeRefused(f"--principal-id {principal_id!r} belongs to tenant {of!r}, not {tenant!r}")


_WILDCARDS = "*?["


def literal_prefix(pattern: str) -> str:
    """The part of a capability pattern before its first wildcard character (``*``, ``?`` or ``[``)."""
    for i, ch in enumerate(pattern):
        if ch in _WILDCARDS:
            return pattern[:i]
    return pattern


def match_all_reason(pattern: str, known: "List[str] | None" = None) -> str:
    """Why this pattern counts as granting every capability ('' when it does not). A pattern without a literal prefix (``*``,
    ``*.*``, ``[a-z]*``, ``?*``...) matches arbitrary names, so it is treated as match-all whatever its text; so is one that
    matches every capability the mission service knows."""
    from fnmatch import fnmatchcase  # noqa: PLC0415 - the matcher the authority guard uses
    if any(ch in _WILDCARDS for ch in pattern) and not literal_prefix(pattern):
        return "it has no literal prefix before its first wildcard, so it matches arbitrary capability names"
    if known and len(known) > 1 and all(fnmatchcase(k, pattern) for k in known):
        return f"it matches every one of the {len(known)} capabilities the mission service knows"
    return ""


def known_capabilities() -> List[str]:
    """The capability names of the mission service's registry (the in-process pilot operators).

    Building the operators would open the replay and authority stores named in the environment; only their manifests are needed
    here, so they are built with those settings hidden (test profile, no stores) and logging muted, and the environment is restored."""
    import logging  # noqa: PLC0415
    hidden = ("AGENTIC_OS_PROFILE", "AGENTIC_OS_REQUIRE_AUTHORITY", "AGENTIC_OS_AUTHORITY_DB", "AGENTIC_OS_REPLAY_DB",
              "AGENTIC_OS_REQUIRE_DURABLE_REPLAY")
    saved = {k: os.environ.get(k) for k in hidden}
    previous_disable = logging.root.manager.disable
    try:
        for k in hidden:
            os.environ.pop(k, None)
        os.environ["AGENTIC_OS_PROFILE"] = "test"
        logging.disable(logging.CRITICAL)
        from .pilots import build_pilot_registry  # noqa: PLC0415
        return sorted(spec.name for spec in build_pilot_registry().all())
    except Exception:  # noqa: BLE001 - the textual rule still applies without it
        return []
    finally:
        logging.disable(previous_disable)
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def put_envelope(db: Optional[str], *, tenant: str, principal_id: str, grants: List[str], usd: float, max_actions: int, days: float,
                 max_tier: int = 1, all_capabilities: bool = False, replace: bool = False, now: Optional[float] = None) -> dict:
    """Write the owner's envelope for ``<tenant>:<principal id>`` and return what was stored (no secrets)."""
    from .authority import AuthorityEnvelope, AutonomyBudget, Grant, SelectorError, SqliteEnvelopeStore  # noqa: PLC0415
    _check_identity(tenant, principal_id)
    path = _db(db)
    caps = [str(g).strip() for g in (grants or []) if str(g).strip()]
    if not caps:
        raise EnvelopeRefused("name at least one capability with --grant: an envelope grants nothing by default")
    if len(set(caps)) != len(caps):
        raise EnvelopeRefused("a capability is named twice")
    if not all_capabilities:
        known = known_capabilities()
        for c in caps:
            why = match_all_reason(c, known)
            if why:
                raise EnvelopeRefused(f"--grant {c!r} grants every capability ({why}): name the capabilities, or add "
                                      "--all-capabilities to state that on purpose")
    if not (isinstance(max_tier, int) and 0 <= max_tier <= 3):
        raise EnvelopeRefused("--max-tier is 0 (reads only), 1 (reversible side effects), 2 or 3")
    if not (usd == usd and 0 <= usd < float("inf")):
        raise EnvelopeRefused("--usd must be a finite number >= 0")
    if not (isinstance(max_actions, int) and max_actions > 0):
        raise EnvelopeRefused("--max-actions must be a whole number > 0")
    if not (days == days and 0 < days <= MAX_DAYS):
        raise EnvelopeRefused(f"--days must be > 0 and at most {MAX_DAYS}: an envelope always ends")
    try:
        grant_objs = tuple(Grant(capability=c, max_tier=max_tier) for c in caps)
    except SelectorError as e:
        raise EnvelopeRefused(f"--grant: {e}") from None
    store = SqliteEnvelopeStore(path)
    key = envelope_key(tenant, principal_id)
    if store.is_revoked(key):
        raise EnvelopeRefused(f"{key} was revoked; a revocation is permanent for that key and the server would refuse a new envelope "
                              "under it")
    previous = store.versions(key)
    if previous and not replace:
        raise EnvelopeRefused(f"{key} already has an envelope (version {previous[-1][0]}); pass --replace to replace it "
                              "(`agentic-os authority list` shows it)")
    now = time.time() if now is None else float(now)
    env = AuthorityEnvelope(
        tenant=tenant, principal=principal_id, mission_id=key, goal=f"missions created by {principal_id} for tenant {tenant}",
        grants=grant_objs, budget=AutonomyBudget(usd=float(usd), max_actions=max_actions, max_children=0, max_depth=0, max_parallel=1),
        may_delegate=False, policy_version="operator-cli-1", issued_at=now, expires_at=now + float(days) * 86400.0,
        revocation_epoch=store.epoch(tenant))      # current for the tenant: a later tenant-wide revocation ends it
    store.put(env)
    out = _view(env, revoked=False)
    if previous:
        out["replaces_version"] = previous[-1][0]
        out["replaces_digest"] = previous[-1][1]
    out["version"] = store.versions(key)[-1][0]
    return out


def _view(env, *, revoked: bool) -> dict:
    return {"key": env.mission_id, "tenant": env.tenant, "principal_id": env.principal,
            "grants": [{"capability": g.capability, "max_tier": g.max_tier} for g in env.grants],
            "usd": env.budget.usd, "max_actions": env.budget.max_actions, "issued_at": env.issued_at, "expires_at": env.expires_at,
            "expired": env.expires_at <= time.time(), "revoked": revoked, "digest": env.digest()}


def list_envelopes(db: Optional[str], *, tenant: str = "") -> List[dict]:
    """Every envelope the mission service would look up (``<tenant>:admin`` and ``<tenant>:requester:<tenant>``), each read through the
    store's integrity checks."""
    from .authority import SqliteEnvelopeStore  # noqa: PLC0415
    path = _db(db)
    if not os.path.exists(path):
        return []
    store = SqliteEnvelopeStore(path)
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as c:
        keys = [r[0] for r in c.execute("SELECT DISTINCT mission_id FROM envelopes ORDER BY mission_id")]
    out = []
    for key in keys:
        t, _, pid = key.partition(":")
        if not (_TENANT.match(t) and _PRINCIPAL.match(pid)) or (tenant and t != tenant):
            continue
        env = store.get(key)
        if env is not None:
            out.append(_view(env, revoked=store.is_revoked(key)))
    return out


def revoke(db: Optional[str], *, tenant: str, principal_id: str) -> bool:
    """Revoke the envelope for ``<tenant>:<principal id>`` (permanent for that key). False when there is none."""
    from .authority import SqliteEnvelopeStore  # noqa: PLC0415
    _check_identity(tenant, principal_id)
    path = _db(db)
    if not os.path.exists(path):
        return False
    store = SqliteEnvelopeStore(path)
    key = envelope_key(tenant, principal_id)
    if store.get(key) is None:
        return False
    store.revoke(key)
    return True


def add_arguments(sub) -> None:
    """The ``authority`` subcommands, for ``agentic-os``'s parser."""
    pe = sub.add_parser("put-envelope", help="store the owner's envelope that authorizes missions for <tenant>:<principal id>")
    pe.add_argument("--tenant", required=True)
    pe.add_argument("--principal-id", required=True, help="'requester:<tenant>' for the tenant token, 'admin' for the admin token")
    pe.add_argument("--grant", action="append", default=[], metavar="CAPABILITY",
                    help="a capability (or fnmatch pattern) the missions may use; repeat it; none by default")
    pe.add_argument("--usd", type=float, required=True, help="the spend ceiling over the envelope's life")
    pe.add_argument("--max-actions", type=int, required=True, help="the most actions over the envelope's life")
    pe.add_argument("--days", type=float, required=True, help=f"the lifetime in days (at most {MAX_DAYS})")
    pe.add_argument("--max-tier", type=int, default=1, help="highest risk tier that runs without an approval (default 1)")
    pe.add_argument("--all-capabilities", action="store_true", help="allow a --grant pattern that matches every capability")
    pe.add_argument("--replace", action="store_true", help="replace the envelope this key already has (refused without it)")
    pe.add_argument("--db", default=None, help="the authority store (default: $AGENTIC_OS_AUTHORITY_DB)")
    pl = sub.add_parser("list", help="the mission envelopes in the store")
    pl.add_argument("--tenant", default="")
    pl.add_argument("--json", action="store_true")
    pl.add_argument("--db", default=None)
    pr = sub.add_parser("revoke", help="revoke the envelope for <tenant>:<principal id> (permanent for that key)")
    pr.add_argument("--tenant", required=True)
    pr.add_argument("--principal-id", required=True)
    pr.add_argument("--db", default=None)


def run(args) -> int:
    try:
        if args.acmd == "put-envelope":
            out = put_envelope(args.db, tenant=args.tenant, principal_id=args.principal_id, grants=args.grant, usd=args.usd,
                               max_actions=args.max_actions, days=args.days, max_tier=args.max_tier,
                               all_capabilities=args.all_capabilities, replace=args.replace)
            if "replaces_version" in out:
                print(f"replaces version {out['replaces_version']} of {out['key']} (digest {out['replaces_digest']})", file=sys.stderr)
            print(json.dumps(out, indent=1))
            return 0
        if args.acmd == "list":
            rows = list_envelopes(args.db, tenant=args.tenant)
            if args.json:
                print(json.dumps(rows, indent=1))
                return 0
            if not rows:
                print("  (no mission envelopes)")
            for r in rows:
                state = "revoked" if r["revoked"] else "expired" if r["expired"] else "active"
                print(f"  {r['key']:40} {state:8} until {time.strftime('%Y-%m-%d %H:%M', time.gmtime(r['expires_at']))}Z  "
                      f"usd={r['usd']:g} actions={r['max_actions']}  {','.join(g['capability'] for g in r['grants'])}")
            return 0
        if args.acmd == "revoke":
            if not revoke(args.db, tenant=args.tenant, principal_id=args.principal_id):
                print(f"no envelope for {envelope_key(args.tenant, args.principal_id)}", file=sys.stderr)
                return 1
            print(f"revoked {envelope_key(args.tenant, args.principal_id)}")
            return 0
    except EnvelopeRefused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error, RuntimeError) as e:       # an unreadable store or one that fails its integrity check
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 2


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="agentic-os authority", description="The owner's envelopes of the mission service.")
    add_arguments(ap.add_subparsers(dest="acmd", required=True))
    return run(ap.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
