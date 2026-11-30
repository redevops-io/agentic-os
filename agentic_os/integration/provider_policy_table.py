"""The provider policy table, and the enforcer that reads it.

``connector_capabilities.yaml`` carries a ``provider_policies`` section; this module loads each entry into a
``runtime_contracts.integration.ProviderPolicy`` (so the schema, its invariants and the data-use defaults are the shared contract's, not
a local reading) and enforces it at two moments:

* **before approval** (``reserve=False``): would this send be allowed, in which window, in which template class, at what cost, and
  would it fit the quota? Nothing is consumed. The answer feeds the approval card.
* **immediately before the send** (``reserve=True``): the same checks against the clock *now*, and the quota slot is taken in the same
  transaction that checked it, so two concurrent sends cannot both take the last slot.

A refusal names its reason (``code``) and, for a quota, when to try again. The enforcer never picks another provider, mode or
binding to get around a refusal.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, List, Mapping, Optional, Tuple

from runtime_contracts.integration import (
    CostModel, DataClass, DataUsePolicy, Environment, MeteredBy, OutsideWindow, ProviderPolicy, QuotaRule, QuotaScope,
    TemplateClassRule, WindowRule, select_policy,
)
from runtime_contracts.integration.connectivity import ConnectivityMode

from ._sqlite import SqliteFile


_NO_CHANNEL: Mapping = {"__unlisted__": True}


def _is_send(operation: str) -> bool:
    return operation.endswith(".send") or operation.endswith(".publish")


def load_provider_policies(path: Optional[Path] = None) -> Tuple[ProviderPolicy, ...]:
    from agentic_os.integrations.business.capabilities import load_connector_capabilities   # noqa: PLC0415
    out: List[ProviderPolicy] = []
    for name, node in ((load_connector_capabilities(path) or {}).get("provider_policies") or {}).items():
        out.append(_policy_from_node(name, node or {}))
    return tuple(out)


def load_channel_policies(path: Optional[Path] = None) -> Mapping[str, Mapping[str, Mapping]]:
    """``provider -> channel -> {policy?, human_agent_window_hours?}`` for a provider that fronts several channels (Chatwoot): the rules of the channel a message
    travels on are those of that channel's own provider policy, enforced in addition to the front provider's. A provider without ``channels:`` has none."""
    from agentic_os.integrations.business.capabilities import load_connector_capabilities   # noqa: PLC0415
    out = {}
    for name, node in ((load_connector_capabilities(path) or {}).get("provider_policies") or {}).items():
        chans = (node or {}).get("channels")
        if chans:
            out[name] = {str(c): dict(v or {}) for c, v in chans.items()}
    return out


def _policy_from_node(provider: str, n: Mapping) -> ProviderPolicy:
    w = n.get("window")
    data_use = {c: DataUsePolicy(c) for c in DataClass}
    for cname, spec in (n.get("data_use") or {}).items():
        c = DataClass(cname)
        data_use[c] = DataUsePolicy(c, retention_days=spec.get("retention_days"), learning_allowed=bool(spec.get("learning_allowed", False)),
                                    training_allowed=bool(spec.get("training_allowed", False)), learning_basis=str(spec.get("learning_basis", "")))
    cost = n.get("cost") or {}
    return ProviderPolicy(
        provider=provider, policy_version=str(n["policy_version"]),
        supported_operations=tuple(n.get("supported_operations") or ()),
        environments=tuple(Environment(e) for e in (n.get("environments") or ("sandbox", "production"))),
        mode=ConnectivityMode(n["mode"]) if n.get("mode") else None,
        restricted=bool(n.get("restricted", False)),
        window=WindowRule(int(w["hours"]), OutsideWindow(w.get("outside_window", "template_only")), bool(w.get("opt_in_required", True))) if w else None,
        template_classes=tuple(TemplateClassRule(k, int(v)) for k, v in (n.get("template_classes") or {}).items()),
        quotas=tuple(QuotaRule(q["name"], int(q["limit"]), int(q["period_seconds"]), QuotaScope(q.get("scope", "credential")), q.get("operation", ""))
                     for q in (n.get("quotas") or ())),
        cost=CostModel(str(cost.get("currency", "USD")), MeteredBy(cost.get("metered_by", "none")), int(cost.get("default_cost_minor", 0))),
        data_use=tuple(data_use[c] for c in DataClass), terms_ref=str(n.get("terms_ref", "")))


_QUOTA_SCHEMA = """
CREATE TABLE IF NOT EXISTS quota_events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, binding_id TEXT NOT NULL, rule TEXT NOT NULL,
  scope_key TEXT NOT NULL, ts REAL NOT NULL);
CREATE INDEX IF NOT EXISTS quota_lookup ON quota_events(tenant, binding_id, rule, scope_key, ts);
"""


class QuotaLedger:
    """Sliding-window counters on SQLite, shared by every process that opens the file."""

    def __init__(self, path: str) -> None:
        self._db = SqliteFile(path, _QUOTA_SCHEMA, what="quota ledger")

    def close(self) -> None:
        self._db.close()

    def prune(self, before: float) -> int:
        with self._db.tx() as c:
            return int(c.execute("DELETE FROM quota_events WHERE ts<?", (before,)).rowcount)


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    code: str = "ok"                           # ok | unsupported_operation | environment_not_supported | outside_window | template_required |
    #                                            unknown_template_class | quota_exceeded:<rule> | no_policy
    reason: str = ""
    retry_after_s: float = 0.0
    cost_minor: int = 0
    currency: str = "USD"
    metered_by: str = "none"
    in_window: Optional[bool] = None            # None when the provider has no window rule or the operation is not a send
    template_class: str = ""
    restricted: bool = False

    def canonical_form(self) -> dict:
        return {"allowed": self.allowed, "code": self.code, "reason": self.reason, "retry_after_s": self.retry_after_s,
                "cost_minor": self.cost_minor, "currency": self.currency, "metered_by": self.metered_by,
                "in_window": self.in_window, "template_class": self.template_class, "restricted": self.restricted}


HUMAN_AGENT = "human_agent"       # the template class that stands for the Messenger / Instagram Human Agent tag


class PolicyEnforcer:
    def __init__(self, policies: Iterable[ProviderPolicy], ledger: QuotaLedger, *, clock: Callable[[], float] = time.time,
                 channels: Optional[Mapping[str, Mapping[str, Mapping]]] = None) -> None:
        self.policies = tuple(policies)
        self.ledger, self.clock = ledger, clock
        self.channels = load_channel_policies() if channels is None else channels

    def policy_for(self, provider: str, mode: Optional[ConnectivityMode]) -> Optional[ProviderPolicy]:
        return select_policy(self.policies, provider=provider, mode=mode)

    def channel_rule(self, provider: str, channel: str) -> Optional[Mapping]:
        """The channel entry of a fronting provider (``{}`` for a channel with no rules of its own), or ``None`` when the provider does not front channels."""
        m = self.channels.get(provider)
        return None if m is None else m.get(channel, _NO_CHANNEL)

    def policy_for_channel(self, provider: str, mode: Optional[ConnectivityMode], channel: str) -> Optional[ProviderPolicy]:
        """The policy whose window and template rules govern a message on ``channel`` through ``provider``: the channel's own, else the provider's."""
        rule = self.channel_rule(provider, channel)
        if rule and rule.get("policy"):
            return self.policy_for(str(rule["policy"]), mode) or self.policy_for(str(rule["policy"]), None)
        return self.policy_for(provider, mode)

    def evaluate(self, *, tenant: str, binding_id: str, provider: str, mode: ConnectivityMode, environment: Environment, operation: str,
                 recipient: str = "", template_class: str = "", last_inbound_at: Optional[float] = None,
                 reserve: bool = False, at: Optional[float] = None, channel: str = "") -> PolicyDecision:
        """The provider's own policy, and for a provider that fronts channels (Chatwoot) also the policy of the channel the message travels on. Both must allow;
        the channel's window, template, cost and quotas are the ones shown. A channel the fronting provider does not list is refused, never assumed."""
        common = dict(tenant=tenant, binding_id=binding_id, mode=mode, environment=environment, operation=operation, recipient=recipient, at=at)
        rule = self.channel_rule(provider, channel) if channel else None
        if rule is None:
            return self._evaluate_one(provider=provider, template_class=template_class, last_inbound_at=last_inbound_at, reserve=reserve, **common)
        now = self.clock() if at is None else at
        if rule is _NO_CHANNEL:
            return PolicyDecision(False, "unsupported_channel", f"{provider} policy does not list the channel {channel}")
        send = _is_send(operation)
        cname = str(rule.get("policy") or "")
        tmpl, li = template_class, last_inbound_at
        if send and tmpl == HUMAN_AGENT:
            hours = rule.get("human_agent_window_hours")
            if not hours:
                return PolicyDecision(False, "unknown_template_class", f"{HUMAN_AGENT!r} is not a template class of {channel}")
            if li is None or now - li > float(hours) * 3600:
                return PolicyDecision(False, "human_agent_window_expired", f"the Human Agent tag covers {int(hours)} h after the person's last message", in_window=False)
            tmpl, li = "", now                                 # the tag stands in for the 24 h window; it is a tag, not a template, and costs nothing
        front = self._evaluate_one(provider=provider, template_class="", last_inbound_at=None, reserve=False, **common)
        if not front.allowed:
            return front
        if not (send and cname):
            return self._evaluate_one(provider=provider, template_class="", last_inbound_at=None, reserve=reserve, **common)
        chan = self._evaluate_one(provider=cname, template_class=tmpl, last_inbound_at=li, reserve=False, **common)
        if not chan.allowed:
            return chan
        if reserve:                                            # both slots are taken now; each is taken in the transaction that checks it
            front = self._evaluate_one(provider=provider, template_class="", last_inbound_at=None, reserve=True, **common)
            if not front.allowed:
                return front
            chan = self._evaluate_one(provider=cname, template_class=tmpl, last_inbound_at=li, reserve=True, **common)
            if not chan.allowed:
                return chan
        return PolicyDecision(True, "ok", in_window=chan.in_window if template_class != HUMAN_AGENT else False, template_class=template_class,
                              cost_minor=chan.cost_minor, currency=chan.currency, metered_by=chan.metered_by if chan.metered_by != "none" else front.metered_by,
                              restricted=front.restricted or chan.restricted)

    def _evaluate_one(self, *, tenant: str, binding_id: str, provider: str, mode: ConnectivityMode, environment: Environment, operation: str,
                      recipient: str = "", template_class: str = "", last_inbound_at: Optional[float] = None,
                      reserve: bool = False, at: Optional[float] = None) -> PolicyDecision:
        now = self.clock() if at is None else at
        pol = self.policy_for(provider, mode)
        if pol is None:
            return PolicyDecision(False, "no_policy", f"no provider policy for {provider}: refused rather than assumed")
        base = dict(restricted=pol.restricted, currency=pol.cost.currency, metered_by=pol.cost.metered_by.value)
        if not pol.supports(operation):
            return PolicyDecision(False, "unsupported_operation", f"{provider} policy does not list {operation}", **base)
        if environment not in pol.environments:
            return PolicyDecision(False, "environment_not_supported", f"{provider} policy does not cover {environment.value}", **base)

        in_window: Optional[bool] = None
        cost = pol.cost.default_cost_minor
        tmpl = template_class
        known = {t.name: t.cost_minor for t in pol.template_classes}
        if tmpl and known and tmpl not in known:
            return PolicyDecision(False, "unknown_template_class", f"{tmpl!r} is not a template class of {provider}", **base)
        if pol.window is not None and _is_send(operation):
            in_window = last_inbound_at is not None and (now - last_inbound_at) <= pol.window.window_hours * 3600
            if not in_window:
                if pol.window.outside_window is OutsideWindow.REFUSED:
                    return PolicyDecision(False, "outside_window", f"more than {pol.window.window_hours} h since the person's last message", in_window=False, **base)
                if pol.window.outside_window is OutsideWindow.TEMPLATE_ONLY and not tmpl:
                    return PolicyDecision(False, "template_required", f"outside the {pol.window.window_hours} h window only an approved template may be sent",
                                          in_window=False, **base)
        if tmpl and tmpl in known:
            cost = known[tmpl]

        # quotas: all rules must have room before any slot is taken, in one transaction
        applicable = [q for q in pol.quotas if not q.operation or q.operation == operation]
        with self.ledger._db.tx() as c:
            pending = []
            for q in applicable:
                key = f"{binding_id}|{recipient}" if q.scope is QuotaScope.RECIPIENT else (binding_id if q.scope is QuotaScope.CREDENTIAL else "*")
                bid = binding_id if q.scope is not QuotaScope.PROVIDER else "*"
                rows = c.execute("SELECT ts FROM quota_events WHERE tenant=? AND binding_id=? AND rule=? AND scope_key=? AND ts>? ORDER BY ts",
                                 (tenant, bid, f"{provider}:{q.name}", key, now - q.period_seconds)).fetchall()
                if len(rows) >= q.limit:
                    oldest_in_budget = rows[len(rows) - q.limit]["ts"]
                    return PolicyDecision(False, f"quota_exceeded:{q.name}", f"{q.name}: {q.limit} per {q.period_seconds} s reached",
                                          retry_after_s=max(0.0, oldest_in_budget + q.period_seconds - now), in_window=in_window,
                                          template_class=tmpl, cost_minor=cost, **base)
                pending.append((bid, f"{provider}:{q.name}", key))
            if reserve:
                for bid, rule, key in pending:
                    c.execute("INSERT INTO quota_events(tenant,binding_id,rule,scope_key,ts) VALUES(?,?,?,?,?)", (tenant, bid, rule, key, now))
        return PolicyDecision(True, "ok", in_window=in_window, template_class=tmpl, cost_minor=cost, **base)
