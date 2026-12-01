"""Workflow W3, the parts: a generated file becomes a public post only as one approval of those exact bytes, on one connection, once.

What this module adds to the outbound boundary (``outbound.py``), and what it reuses.

REUSED, not re-implemented
* ``governed_writes.media``: the tenant-owned media ledger (``Ledger``: which file a tenant made, from what, whether a model had a part in it), the export-target
  to channel-kind table (``TARGET_CHANNELS``), the schedule rules (``parse_when``, ``MIN_LEAD_S``: never "now"), the media service client (``VibexgenOperator.download``)
  and the Postiz public-API client (``PostizClient``: upload, create_post, the month calendar).
* ``integration.outbound``: approvals bound to one effect and its content digest and the connection's fingerprint, the single-use dispatch door, the kill switch, the
  outbox and its unknown-outcome rule, the hash-chained audit, receipts and reconcile. Nothing here decides who may act.
* ``apps/social-autopilot`` ``_visual_media``: the acceptance rule for a VibeXGen ``visual.export`` result (exactly one file, validated, an AI-generated file labelled
  by burn). ``asset_from_visual_export`` is the same rule; a test runs both on the same inputs.

ADDED
* ``PublishingPolicy.normalize``: turns the arguments of ``social.post.draft`` / ``social.post.schedule`` into the effect's payload. The label and the provenance come from
  the asset source, never from the caller; the idempotency key must be the derived one (asset SHA-256 + connection + channel + canonical time + mode), so no entry
  point can post the same file to the same channel at the same time twice by choosing another key.
* ``PublishingPolicy.verify``: a guard hook (``BoundaryGuard.verifiers``) that runs before the approval is spent and before a quota slot is taken: the file's bytes are
  fetched again and must hash to the approved SHA-256 (one changed byte voids the approval), the AI label is checked again, the time is still ahead, the channel still exists.
* ``PostizPublisher`` and ``postiz_adapter_factory``: the Postiz adapter (a ``legacy_adapters.ClientAdapter``, so a ``GovernedAdapter`` that posts only with the boundary's ticket); it hashes the bytes it uploads, so what was verified is what is sent.
* ``PublicationLedger``, ``tag_link`` / ``parse_utm`` and ``attribution``: which publication a lead came from.

FIXTURE-TESTED: nothing here ran against Postiz or any platform; see ``docs/integrations/W3.md``.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from agentic_os.dispatch_guard import provider_effect
from agentic_os.governed_writes import media
from agentic_os.governed_writes.apps import NotApplied, OutcomeUnknown

from ._sqlite import SqliteFile
from .legacy_adapters import ClientAdapter
from .outbound import Refused, TicketMint
from .outbox import DefiniteFailure, Effect, GuardDecision, LookupResult, SendOutcome

RULES_PATH = Path(__file__).with_name("publishing_rules.yaml")
CAPABILITIES = ("social.post.draft", "social.post.schedule")
PUBLICATION_CARD_SCHEMA = "aos.approval-card/publication/v1"
OPERATION = "content.publish"
UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")
_SHA = re.compile(r"^[0-9a-f]{64}$")
#: refusals that mean "a service did not answer", not "no": nothing is claimed for them, and the same call can be made again once the service is back
TRANSIENT_CODES = {"asset_unreadable", "channels_unreadable", "asset_source_unavailable"}
#: how long a file read by :meth:`PublishingPolicy.precheck` counts as read by the guard's own check straight after it (the adapter hashes what it uploads, whatever this says)
VERIFIED_FOR_S = 10.0


# ═══ the rules ═══════════════════════════════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class ChannelRule:
    kind: str
    platform: str
    known: bool
    caption_max_chars: Optional[int]
    caption_status: str                 # verified | unverified
    disclosure_requirement: str
    disclosure_status: str
    disclosure_set_by_product: bool


@dataclass(frozen=True)
class PublishingRules:
    policy_version: str
    local: Mapping[str, Any]
    channels: Mapping[str, ChannelRule]

    def channel(self, kind: str) -> ChannelRule:
        k = str(kind).split("-", 1)[0].lower()
        r = self.channels.get(k)
        return r if r is not None else ChannelRule(k, "unknown", False, None, "unverified", "not recorded", "unverified", False)


def load_rules(path: Optional[Path] = None) -> PublishingRules:
    import yaml   # noqa: PLC0415
    doc = yaml.safe_load((path or RULES_PATH).read_text()) or {}
    out: Dict[str, ChannelRule] = {}
    for kind, n in (doc.get("channels") or {}).items():
        cap, dis = n.get("caption_max_chars") or {}, n.get("ai_disclosure") or {}
        out[kind] = ChannelRule(kind, str(n.get("platform", "")), True, int(cap["value"]) if cap.get("value") else None, str(cap.get("status", "unverified")),
                                str(dis.get("platform_requirement", "not recorded")), str(dis.get("status", "unverified")), bool(dis.get("set_by_this_product", False)))
    return PublishingRules(str(doc.get("policy_version", "")), dict(doc.get("local_rules") or {}), out)


# ═══ the asset: bytes, a hash, a label, a provenance ═════════════════════════════════════════════════
@dataclass(frozen=True)
class AssetInfo:
    asset_id: str                       # as agents see it (8-4-4-4-12)
    sha256: str
    bytes: int
    media_type: str
    target: str                         # the export target: instagram_reel, youtube_short, ...
    ai_generated: bool
    ai_label: str                       # "burn" when the exporter burned the label into the picture
    sources: Tuple[str, ...] = ()       # what it was made from, from the media ledger
    origin: str = "vibexgen"

    def public(self) -> Dict[str, Any]:
        """What goes into the effect (and so into the digest an approval names)."""
        return {"asset_id": self.asset_id, "sha256": self.sha256, "bytes": self.bytes, "media_type": self.media_type, "target": self.target,
                "ai_generated": self.ai_generated, "ai_label": self.ai_label, "sources": list(self.sources), "origin": self.origin}


class AssetSource(Protocol):
    def describe(self, tenant: str, asset_id: str) -> Optional[AssetInfo]: ...
    def fetch(self, tenant: str, asset_id: str) -> bytes: ...


class LedgerAssetSource:
    """VibeXGen files as ``governed_writes.media`` already knows them: ``Ledger`` says which tenant made a file and how, the operator gives the bytes."""

    def __init__(self, ledger: media.Ledger, operator: Any) -> None:
        self.ledger, self.operator = ledger, operator

    def describe(self, tenant: str, asset_id: str) -> Optional[AssetInfo]:
        try:
            raw = media.asset_id(asset_id)
        except ValueError:
            return None
        e = self.ledger.get(tenant, raw)
        if e is None or e.get("how") != "export" or e.get("target") not in media.TARGET_CHANNELS or not _SHA.match(str(e.get("sha256") or "")):
            return None
        return AssetInfo(media.public_id(raw), str(e["sha256"]), int(e.get("bytes") or 0), str(e.get("media_type") or ""), str(e["target"]), bool(e.get("ai_generated")),
                         str(e.get("ai_label") or ""), tuple(self.ledger.sources(tenant, raw)))

    def fetch(self, tenant: str, asset_id: str) -> bytes:
        return self.operator.download(media.asset_id(asset_id), tenant=tenant)


class OperatorAssetSource:
    """VibeXGen files as the media service itself describes them (``aos.vibexgen-asset/v1``, docs/integrations/VIBEXGEN_ASSET_CONTRACT.md): the SHA-256 is that of the stored
    bytes at the moment of asking, the AI label counts as burned in only when the exporter's record is bound to those bytes, and a file that is not a finished export is not
    postable. Nothing is taken from a ledger of this side's own making, so a file that changed, or was never exported, cannot be approved. A service that cannot be asked is
    :class:`NotApplied` (the policy reads that as "cannot tell": a transient refusal, never "no such file")."""

    def __init__(self, operator: Any, ledger: Optional[media.Ledger] = None) -> None:
        self.operator, self.ledger = operator, ledger

    def describe(self, tenant: str, asset_id: str) -> Optional[AssetInfo]:
        try:
            raw = media.asset_id(asset_id)
        except ValueError:
            return None
        doc = self.operator.describe(raw, tenant=tenant)
        if doc is None:
            return None
        exp, label, prov = doc.get("export") or {}, doc.get("ai_label") or {}, doc.get("provenance") or {}
        finished = exp.get("state") == "finished_export" and exp.get("downloadable") is True and (doc.get("integrity") or {}).get("matches") is True
        sources = []
        for step in prov.get("lineage") or []:
            if step.get("library_item"):
                sources.append(f"library item {step['library_item']}")
            if step.get("model"):
                sources.append(f"generated {step.get('asset_id')}")
        if prov.get("model"):
            sources.append(f"generated {raw}")
        ai = bool(doc.get("ai_generated"))
        return AssetInfo(media.public_id(raw), str(doc.get("sha256") or ""), int(doc.get("bytes") or 0), str(doc.get("media_type") or ""),
                         str(exp.get("target") or "") if finished else "", ai, "burn" if (ai and label.get("verified") is True and label.get("mode") == "burn") else "",
                         tuple(sorted(set(sources))))

    def fetch(self, tenant: str, asset_id: str) -> bytes:
        return self.operator.download(media.asset_id(asset_id), tenant=tenant, require_hash=True)


class MemoryAssetSource:
    """Files held in memory: for an app whose output is not in VibeXGen's ledger, and for tests. ``put`` records the SHA-256 of the bytes it is given."""

    def __init__(self) -> None:
        self._files: Dict[Tuple[str, str], Tuple[AssetInfo, bytes]] = {}

    def put(self, tenant: str, asset_id: str, data: bytes, *, media_type: str, target: str, ai_generated: bool, ai_label: str = "", sources: Sequence[str] = (),
            origin: str = "app") -> AssetInfo:
        info = AssetInfo(asset_id, hashlib.sha256(data).hexdigest(), len(data), media_type, target, ai_generated, ai_label, tuple(sources), origin)
        self._files[(tenant, asset_id)] = (info, data)
        return info

    def replace_bytes(self, tenant: str, asset_id: str, data: bytes) -> None:
        """Change the bytes and NOT the recorded hash (the file changed under the record)."""
        info, _ = self._files[(tenant, asset_id)]
        self._files[(tenant, asset_id)] = (info, data)

    def describe(self, tenant: str, asset_id: str) -> Optional[AssetInfo]:
        got = self._files.get((tenant, asset_id))
        return got[0] if got else None

    def fetch(self, tenant: str, asset_id: str) -> bytes:
        got = self._files.get((tenant, asset_id))
        if got is None:
            raise NotApplied("there is no such file")
        return got[1]


def asset_from_visual_export(export: Any, tenant: str, ledger: media.Ledger, *, by: str = "vibexgen") -> AssetInfo:
    """A VibeXGen ``visual.export`` result as the cross-app contract carries it (``vx-vibexgen-app/tests/test_cross_app.py``), recorded in the media ledger and
    returned as an :class:`AssetInfo`. The acceptance rule is ``apps/social-autopilot/core._visual_media``'s: a finished and validated export, exactly one file, and an
    AI-generated one only with the label burned in. Anything else raises :class:`Refused` with the same reason that function gives."""
    if not isinstance(export, dict):
        raise Refused("no_export", "no visual export was provided")
    if export.get("status") != "ok":
        raise Refused("export_not_usable", f"the visual export is not usable: {export.get('error') or export.get('status')}")
    arts = export.get("artifacts") or []
    if len(arts) != 1 or not isinstance(arts[0], dict) or not arts[0].get("asset"):
        raise Refused("export_not_one_file", "expected exactly one exported file")
    if not (export.get("validation") or {}).get("ok"):
        raise Refused("export_invalid", "the export does not meet its platform's requirements")
    if export.get("ai_generated") and export.get("ai_label") != "burn":
        raise Refused("ai_label_missing", "the media is AI-generated but carries no AI-generated label")
    a = arts[0]
    if export.get("target") not in media.TARGET_CHANNELS or not _SHA.match(str(a.get("sha256") or "")):
        raise Refused("export_incomplete", "the export names no known target or no SHA-256")
    raw = str(a["asset"])
    ledger.record(tenant, {**a, "how": "export", "target": export["target"], "ai_label": str(export.get("ai_label") or ""), "by": by,
                           "ai_generated": bool(export.get("ai_generated")), "parents": []})
    return LedgerAssetSource(ledger, None).describe(tenant, media.public_id(raw))     # type: ignore[arg-type]


# ═══ time, keys, links ═══════════════════════════════════════════════════════════════════════════════
def canonical_when(value: str) -> str:
    """``2027-01-31T15:00:00+01:00`` and ``2027-01-31T14:00:00Z`` are one moment: both become ``2027-01-31T14:00:00Z``."""
    try:
        at = _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise Refused("invalid_schedule", "scheduled_for must be an ISO 8601 time such as 2027-01-31T15:00:00Z") from None
    if at.tzinfo is None:
        raise Refused("invalid_schedule", "the time needs a time zone (end it with Z for UTC)")
    return at.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def idempotency_key_for(tenant: str, binding_id: str, mode: str, asset_sha256: str, channel_ref: str, scheduled_for: str = "") -> str:
    """The one idempotency key of a publication: the file's SHA-256, the connection, the channel, the canonical time and the mode. A caller that names another key is refused."""
    when = canonical_when(scheduled_for) if scheduled_for else ""
    return "w3-" + hashlib.sha256(json.dumps([tenant, binding_id, mode, asset_sha256, channel_ref, when]).encode()).hexdigest()


def publication_id(key: str) -> str:
    return "pub-" + key.removeprefix("w3-")[:12]


def tag_link(url: str, **utm: str) -> str:
    """``url`` with ``utm_*`` parameters set (they replace the same names already there; every other parameter is kept). Only http and https links."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("a tracked link is an http or https URL")
    bad = [k for k in utm if k not in UTM_KEYS]
    if bad:
        raise ValueError(f"not a utm parameter: {', '.join(bad)}")
    kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in utm]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept + [(k, str(v)) for k, v in utm.items() if v]), parts.fragment))


def parse_utm(url: str) -> Dict[str, str]:
    return {k: v for k, v in parse_qsl(urlsplit(url).query) if k in UTM_KEYS and v}


_URL = re.compile(r"https?://[^\s<>\"']+")


def _utm_in_text(text: str, utm: Mapping[str, str]) -> bool:
    links = [parse_utm(u.rstrip(".,);")) for u in _URL.findall(text)]
    return any(all(l.get(k) == str(v) for k, v in utm.items()) for l in links)


# ═══ which publication a lead came from ══════════════════════════════════════════════════════════════
_LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS publications(
  pub_id TEXT NOT NULL, tenant TEXT NOT NULL, binding_id TEXT NOT NULL, effect_id TEXT NOT NULL, mode TEXT NOT NULL, asset_sha256 TEXT NOT NULL, asset_id TEXT NOT NULL,
  channel_ref TEXT NOT NULL, channel_kind TEXT NOT NULL, scheduled_for TEXT NOT NULL, utm TEXT NOT NULL, entry_point TEXT NOT NULL, proposed_at REAL NOT NULL,
  PRIMARY KEY(tenant, pub_id));
CREATE INDEX IF NOT EXISTS publications_asset ON publications(tenant, asset_sha256, channel_ref);
"""


class PublicationLedger:
    """One row per publication proposed (keyed by the derived id, so a repeated proposal is the same row)."""

    def __init__(self, path: str, *, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._db = SqliteFile(path, _LEDGER_SCHEMA, what="publication ledger")

    def close(self) -> None:
        self._db.close()

    def record(self, *, pub_id: str, tenant: str, binding_id: str, effect_id: str, mode: str, asset_sha256: str, asset_id: str, channel_ref: str, channel_kind: str,
               scheduled_for: str, utm: Mapping[str, str], entry_point: str) -> None:
        with self._db.tx() as c:
            c.execute("INSERT OR IGNORE INTO publications VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (pub_id, tenant, binding_id, effect_id, mode, asset_sha256, asset_id, channel_ref, channel_kind, scheduled_for or "", json.dumps(dict(utm), sort_keys=True),
                       entry_point, self.clock()))

    def get(self, tenant: str, pub_id: str) -> Optional[Dict[str, Any]]:
        with self._db.tx() as c:
            r = c.execute("SELECT * FROM publications WHERE tenant=? AND pub_id=?", (tenant, pub_id)).fetchone()
        return self._row(r) if r else None

    def by_effect(self, tenant: str, effect_id: str) -> Optional[Dict[str, Any]]:
        with self._db.tx() as c:
            r = c.execute("SELECT * FROM publications WHERE tenant=? AND effect_id=?", (tenant, effect_id)).fetchone()
        return self._row(r) if r else None

    def for_asset(self, tenant: str, asset_sha256: str, channel_ref: str = "") -> List[Dict[str, Any]]:
        with self._db.tx() as c:
            rows = c.execute("SELECT * FROM publications WHERE tenant=? AND asset_sha256=?" + (" AND channel_ref=?" if channel_ref else "") + " ORDER BY proposed_at",
                             (tenant, asset_sha256, channel_ref) if channel_ref else (tenant, asset_sha256)).fetchall()
        return [self._row(r) for r in rows]

    def all(self, tenant: str) -> List[Dict[str, Any]]:
        with self._db.tx() as c:
            return [self._row(r) for r in c.execute("SELECT * FROM publications WHERE tenant=? ORDER BY proposed_at, pub_id", (tenant,))]

    @staticmethod
    def _row(r: Any) -> Dict[str, Any]:
        d = dict(r)
        d["utm"] = json.loads(d["utm"])
        return d


# ═══ the policy: what a publication must be, and whether it still is ═════════════════════════════════
ChannelLister = Callable[[str, str], Sequence[Mapping[str, Any]]]       # (tenant, binding_id) -> [{id, name, kind, disabled}]


@dataclass
class PublishingPolicy:
    assets: Any                                            # an AssetSource
    channels: ChannelLister
    rules: PublishingRules = field(default_factory=load_rules)
    clock: Callable[[], float] = time.time
    ledger: Optional[PublicationLedger] = None
    _checked: Dict[str, float] = field(default_factory=dict, repr=False)

    def install(self, boundary: Any) -> "PublishingPolicy":
        """Attach to a boundary: its effects are normalised here, its guard asks :meth:`verify` before any approval is spent, and :meth:`precheck` decides before an effect is
        claimed whether the services it needs (the media service, Postiz) answer at all."""
        boundary.publishing = self
        g = boundary.guard
        if self.verify not in g.verifiers:
            g.verifiers.append(self.verify)
            g.prechecks.append(self.precheck)
            g.transient_codes |= TRANSIENT_CODES
        return self

    # ── from arguments to the effect's payload ───────────────────────────────────────────────────────
    def normalize(self, capability: str, a: Mapping[str, Any], payload: Dict[str, Any], *, tenant: str, binding: Any) -> Dict[str, Any]:
        mode = "draft" if capability == "social.post.draft" else "schedule"
        text = str(a.get("text") or "").strip()
        if not text:
            raise Refused("invalid_request", "a post needs text")
        claim = a.get("asset")
        if not isinstance(claim, Mapping) or not claim.get("asset_id") or not _SHA.match(str(claim.get("sha256") or "")):
            raise Refused("invalid_request", "asset must name the file (asset_id) and the SHA-256 the person will approve")
        info = self._describe(tenant, str(claim["asset_id"]))
        if info is None:
            raise Refused("unknown_asset", "there is no such exported media file of yours")
        if info.sha256 != claim["sha256"]:
            raise Refused("asset_sha_mismatch", "the SHA-256 named is not the file's: the approval names the bytes, so it must name the right ones")
        if info.target not in media.TARGET_CHANNELS:
            raise Refused("asset_not_exported", "only a file made by media.export for a platform can be posted")
        self._label_rule(info)
        if info.bytes > media.MAX_MEDIA_BYTES:
            raise Refused("asset_too_large", "the file is too large to post")
        channel = self._channel(tenant, binding.binding_id, str(a.get("channel_ref") or ""))
        kind = str(channel["kind"]).split("-", 1)[0].lower()
        if kind not in media.TARGET_CHANNELS[info.target]:
            raise Refused("asset_not_for_channel", f"this file was exported for {info.target}, which is not for a {kind} channel")
        when = ""
        if mode == "schedule":
            if not a.get("scheduled_for"):
                raise Refused("invalid_schedule", "a scheduled post needs scheduled_for")
            when = self._when(str(a["scheduled_for"]))
        elif a.get("scheduled_for"):
            raise Refused("invalid_schedule", "a draft has no time; schedule the post to give it one")
        key = idempotency_key_for(tenant, binding.binding_id, mode, info.sha256, str(channel["id"]), when)
        if str(a.get("idempotency_key")) != key:
            raise Refused("idempotency_key_mismatch", "the key of a publication is derived from the file, connection, channel and time: use publishing.idempotency_key_for")
        utm = {k: str(v) for k, v in dict(a.get("utm") or {}).items()}
        if utm and (any(k not in UTM_KEYS for k in utm) or not _utm_in_text(text, utm)):
            raise Refused("utm_not_in_text", "the utm values named must be the ones on a link in the text, so the approval shows the link that will be posted")
        out = {"text": text, "channel_ref": str(channel["id"]), "channel_kind": kind, "channel_name": str(channel["name"]), "mode": mode, "asset": info.public(),
               "content_sha256": hashlib.sha256(json.dumps([text, info.sha256, str(channel["id"]), when]).encode()).hexdigest()}
        if when:
            out["scheduled_for"] = when
        if utm:
            out["utm"] = utm
        return out

    def _describe(self, tenant: str, asset_id: str) -> Optional[AssetInfo]:
        try:
            return self.assets.describe(tenant, asset_id)
        except (NotApplied, OutcomeUnknown):
            raise Refused("asset_source_unavailable", "the media service did not answer", transient=True) from None

    def _label_rule(self, info: AssetInfo) -> None:
        if self.rules.local.get("ai_generated_requires_burned_label", True):
            if info.ai_generated and info.ai_label != "burn":
                raise Refused("ai_label_missing", "the file is AI-generated and does not carry the AI-generated label burned into it")
            if not info.ai_generated and any(s.startswith("generated ") for s in info.sources):
                raise Refused("ai_provenance_mismatch", "the file says no model had a part in it, but it was made from a generated one")

    def _channel(self, tenant: str, binding_id: str, channel_id: str) -> Mapping[str, Any]:
        if not channel_id:
            raise Refused("invalid_request", "a post needs channel_ref (the channel's id in Postiz)")
        try:
            rows = list(self.channels(tenant, binding_id))
        except (NotApplied, OutcomeUnknown):
            raise Refused("channels_unreadable", "the connection's channels could not be read", transient=True) from None
        found = next((c for c in rows if str(c.get("id")) == channel_id), None)
        if found is None:
            raise Refused("unknown_channel", "there is no such channel on this connection")
        if found.get("disabled"):
            raise Refused("channel_disabled", f"the channel {found.get('name')} is disabled")
        return found

    def _when(self, value: str) -> str:
        iso = canonical_when(value)
        at = _dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
        now = self.clock()
        if at < now + media.MIN_LEAD_S:
            raise Refused("schedule_too_close", f"a post can only be scheduled at least {media.MIN_LEAD_S // 60} minutes ahead: publishing now is not offered")
        if at > now + media.MAX_AHEAD_S:
            raise Refused("schedule_too_far", "a post can be scheduled at most a year ahead")
        return iso

    # ── the guard hook ───────────────────────────────────────────────────────────────────────────────
    def verify(self, effect: Effect, execution: bool) -> Optional[GuardDecision]:
        """Is the effect still exactly what a person was shown? ``None`` when nothing is wrong. Called with the file's bytes read again (at proposal, to build the card, and
        at execution before the approval is spent)."""
        p = effect.payload
        if effect.operation != OPERATION or "asset" not in p:
            return None
        named = p["asset"]

        def no(code: str, reason: str) -> GuardDecision:
            return GuardDecision(False, code, reason)
        if execution and self._fresh(effect):
            return None                                        # read a moment ago by the pre-claim check; the adapter hashes the bytes it uploads in any case
        try:
            info = self._describe(effect.tenant, str(named["asset_id"]))
        except Refused as e:
            return no(e.code, e.reason)
        if info is None:
            return no("asset_unknown", "the file is no longer in the media ledger")
        if info.sha256 != named["sha256"]:
            return no("asset_changed", "the recorded SHA-256 of the file is not the one approved")
        try:
            self._label_rule(info)
        except Refused as e:
            return no(e.code, e.reason)
        if p.get("mode") == "schedule":
            at = _dt.datetime.fromisoformat(str(p["scheduled_for"]).replace("Z", "+00:00")).timestamp()
            if at < self.clock() + media.MIN_LEAD_S:
                return no("schedule_too_close", f"the time is now less than {media.MIN_LEAD_S // 60} minutes ahead: the person could no longer stop it in Postiz; propose it again")
        try:
            self._channel(effect.tenant, effect.binding_id, str(p["channel_ref"]))
        except Refused as e:
            return no(e.code, e.reason)
        try:
            data = self.assets.fetch(effect.tenant, str(named["asset_id"]))
        except (NotApplied, OutcomeUnknown):
            return no("asset_unreadable", "the file could not be read to check it against the approved SHA-256")
        if hashlib.sha256(data).hexdigest() != named["sha256"] or len(data) != int(named["bytes"]):
            return no("asset_changed", "the file's bytes are not the ones that were approved (its SHA-256 differs)")
        return None

    def _fresh(self, effect: Effect) -> bool:
        at = self._checked.get(effect.effect_id)
        return at is not None and time.monotonic() - at < VERIFIED_FOR_S

    def precheck(self, effect: Effect) -> Optional[GuardDecision]:
        """Before the effect is claimed: the same checks as :meth:`verify` at execution. A pass is remembered for a few seconds so the guard's own check straight after does not read the
        file again. A refusal here whose code is transient (a service did not answer) claims nothing; any other refusal is left to the guard, which records it against the effect."""
        if "asset" not in effect.payload or effect.operation != OPERATION:
            return None
        self._checked.pop(effect.effect_id, None)
        d = self.verify(effect, True)
        now = time.monotonic()
        for k in [k for k, t in self._checked.items() if now - t >= VERIFIED_FOR_S]:
            del self._checked[k]
        if d is None:
            self._checked[effect.effect_id] = now
        return d

    def notes(self, effect: Effect) -> Dict[str, Any]:
        """Facts for the card that are warnings, not refusals."""
        p, warnings = effect.payload, []
        rule = self.rules.channel(str(p.get("channel_kind") or ""))
        if not rule.known:
            warnings.append("channel_rules_unknown")
        if rule.caption_max_chars and len(str(p.get("text") or "")) > rule.caption_max_chars:
            warnings.append("caption_may_exceed_platform_limit" + ("" if rule.caption_status == "verified" else "_unverified"))
        if (p.get("asset") or {}).get("ai_generated") and not rule.disclosure_set_by_product:
            warnings.append("platform_ai_disclosure_not_set_by_this_product")
        prev = []
        if self.ledger is not None and p.get("asset"):
            prev = [r for r in self.ledger.for_asset(effect.tenant, p["asset"]["sha256"], str(p.get("channel_ref") or "")) if r["effect_id"] != effect.effect_id]
            if prev:
                warnings.append("asset_already_proposed_for_this_channel")
        return {"warnings": warnings, "rule": rule, "previous": prev}


# ═══ the adapter ═════════════════════════════════════════════════════════════════════════════════════
_SUFFIX = {"video/mp4": ".mp4", "image/png": ".png", "image/jpeg": ".jpg", "video/quicktime": ".mov", "video/webm": ".webm"}


class PostizPublisher:
    """The two operations of the Postiz adapter (a :class:`~.legacy_adapters.ClientAdapter` table: the adapter is a ``GovernedAdapter`` and posts only with the boundary's ticket).
    ``publish``: the bytes are fetched, hashed against the approved SHA-256 and uploaded as the same buffer; the post is a draft or a scheduled post (never "now"). A refusal Postiz
    made, or a request that never left, is a definite failure; anything else is an unknown outcome the outbox does not resend. ``lookup``: read-only, for a reconcile."""

    def __init__(self, client: Any, assets: Any, clock: Callable[[], float] = time.time) -> None:
        self.client, self.assets, self.clock = client, assets, clock

    @provider_effect(OPERATION, "postiz")                       # refuses outside a boundary dispatch: the adapter's ticket is what lets it act
    def publish(self, effect: Effect, token: str) -> SendOutcome:
        if effect.operation != OPERATION:
            raise DefiniteFailure(f"no adapter operation {effect.operation} for postiz")
        p, uploaded = effect.payload, None
        named = p.get("asset")
        try:
            if named:
                data = self.assets.fetch(effect.tenant, str(named["asset_id"]))
                if hashlib.sha256(data).hexdigest() != named["sha256"]:
                    raise DefiniteFailure("asset_changed: the bytes are not the approved ones; nothing was uploaded")
                uploaded = self.client.upload(data, str(named["asset_id"]) + _SUFFIX.get(str(named["media_type"]), ""), str(named["media_type"]))
            when = str(p.get("scheduled_for") or "") or _dt.datetime.fromtimestamp(self.clock(), _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            when = when.replace("Z", ".000Z") if "." not in when else when
            before = self._ids(when)                        # what the calendar holds before the post, to recognise it if Postiz does not name it
            pid = self.client.create_post(kind=str(p["mode"]), when=when, channel=str(p["channel_ref"]), caption=str(p["text"]), media=uploaded, channel_kind=str(p.get("channel_kind") or ""))
        except NotApplied as e:
            raise DefiniteFailure(str(e)[:160]) from None
        if not pid:                                  # an older Postiz does not name the post: only ONE new matching calendar entry may be taken for it
            new = [x for x in self._calendar(when) if str(x.get("id")) not in before and self._matches(x, p)]
            if len(new) != 1:
                raise OutcomeUnknown(f"Postiz accepted the post without naming it, and {len(new)} new calendar entries match it")
            pid = str(new[0]["id"])
        return SendOutcome("sent", provider_ref=str(pid))

    def _moment(self, when: str) -> _dt.datetime:
        return _dt.datetime.fromisoformat(when.replace("Z", "+00:00"))

    def _calendar(self, when: str) -> List[Dict[str, Any]]:
        try:
            return list(self.client.posts_in_month(self._moment(when)))
        except (NotApplied, OutcomeUnknown):
            return []

    def _ids(self, when: str) -> set:
        return {str(x.get("id")) for x in self._calendar(when)}

    @staticmethod
    def _matches(entry: Mapping[str, Any], p: Mapping[str, Any]) -> bool:
        wanted = "QUEUE" if p.get("mode") == "schedule" else "DRAFT"
        return (str((entry.get("integration") or {}).get("id")) == str(p["channel_ref"]) and str(entry.get("state")) == wanted and str(p["text"]) in str(entry.get("content") or ""))

    def lookup(self, effect: Effect) -> LookupResult:
        """Read-only: is there a post on the channel in the right state with this text (and, for a scheduled one, this time)? A calendar that cannot be read says nothing."""
        p = effect.payload
        when = str(p.get("scheduled_for") or "") or _dt.datetime.fromtimestamp(self.clock(), _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            rows = list(self.client.posts_in_month(self._moment(when)))
        except (NotApplied, OutcomeUnknown) as e:
            return LookupResult(None, error=str(e)[:120])
        hits = [x for x in rows if self._matches(x, p) and (p.get("mode") != "schedule" or str(x.get("publishDate") or "")[:16] == when[:16])]
        if len(hits) == 1:
            return LookupResult(True, provider_ref=str(hits[0]["id"]))
        if not hits:
            return LookupResult(False)
        return LookupResult(None, error=f"{len(hits)} calendar entries match: it cannot be told which is this one")


def postiz_adapter_factory(mint: TicketMint, *, assets: Any, base_url: str = "", transport: Any = None, clock: Callable[[], float] = time.time) -> Callable[[Any, str], ClientAdapter]:
    """``(binding, credential) -> adapter``: the connection's own endpoint (``binding.base_url``, else ``base_url``) and credential; no other is ever tried."""
    def make(binding: Any, credential: str) -> ClientAdapter:
        client = media.PostizClient((binding.base_url or base_url).rstrip("/"), credential, transport=transport)
        pub = PostizPublisher(client, assets, clock)
        return ClientAdapter(mint, provider="postiz", operations={OPERATION: pub.publish}, lookups={OPERATION: pub.lookup})
    return make


def channel_lister(bindings: Any, secrets: Any, *, base_url: str = "", transport: Any = None) -> ChannelLister:
    """Reads a connection's channels (a read: no ticket is needed) with that connection's own endpoint and credential (``bindings.get`` and ``bindings.resolve_credential``'s rule:
    no other credential is ever tried). A connection that is gone or has no credential cannot be read: the caller gets ``NotApplied`` and the request is deferred."""
    from .bindings import CredentialUnavailable, resolve_credential   # noqa: PLC0415

    def lister(tenant: str, binding_id: str) -> Sequence[Mapping[str, Any]]:
        b = bindings.get(tenant, binding_id)
        if b is None:
            raise NotApplied("there is no such connection")
        try:
            credential = resolve_credential(b, secrets)
        except CredentialUnavailable:
            raise NotApplied("the connection has no credential") from None
        return media.PostizClient((b.base_url or base_url).rstrip("/"), credential, transport=transport).channels()
    return lister


# ═══ the card ════════════════════════════════════════════════════════════════════════════════════════
def typed_publication_card(card: Mapping[str, Any], effect: Effect, policy: Optional[PublishingPolicy] = None) -> Dict[str, Any]:
    """``aos.approval-card/publication/v1``: what a person is shown before a public post, with the file's identity, its AI label and the SHA-256 the approval names.
    ``card`` is the card the guard built (``approval_card.build_card``); every fact here is also a row in the approval's ``changes``, so a UI that does not know this
    schema shows the same thing as rows."""
    p = effect.payload
    asset = dict(p.get("asset") or {})
    notes = policy.notes(effect) if policy is not None else {"warnings": [], "rule": None, "previous": []}
    rule: Optional[ChannelRule] = notes["rule"]
    scheduled = p.get("mode") == "schedule"
    kind = "video" if str(asset.get("media_type", "")).startswith("video/") else "image" if str(asset.get("media_type", "")).startswith("image/") else "file"
    return {"schema": PUBLICATION_CARD_SCHEMA, "kind": "publication", "as_of": card.get("as_of"), "operation": effect.operation,
            "post": {"text": p.get("text"), "mode": p.get("mode"), "scheduled_for": p.get("scheduled_for"), "utm": p.get("utm") or None,
                     "channel": {"ref": p.get("channel_ref"), "kind": p.get("channel_kind"), "name": p.get("channel_name")}},
            "asset": {"asset_id": asset.get("asset_id"), "sha256": asset.get("sha256"), "bytes": asset.get("bytes"), "media_type": asset.get("media_type"), "target": asset.get("target"),
                      "origin": asset.get("origin"), "sources": asset.get("sources") or [], "ai_generated": bool(asset.get("ai_generated")), "ai_label": asset.get("ai_label") or None,
                      "label": ("AI-generated, and the label is burned into the picture" if asset.get("ai_generated") and asset.get("ai_label") == "burn" else
                                "AI-generated and NOT labelled: this cannot be posted" if asset.get("ai_generated") else "no model had a part in it"),
                      "preview": {"kind": kind, "media_type": asset.get("media_type"), "bytes": asset.get("bytes"), "sha256": asset.get("sha256"), "url": None}},
            "what_happens": (f"Handed to Postiz to publish at {p.get('scheduled_for')}. You can still stop it in Postiz until then; this product cannot recall it."
                             if scheduled else "Saved as a draft in Postiz. Nothing is published."),
            "binding": card.get("binding"), "provider_policy": card.get("provider_policy"),
            "authorization": {"kind": "per_action", "approving": "this post and exactly this file (its SHA-256) only",
                              "standing": {"policy_id": None, "covered": False, "code": "publication_never_standing",
                                           "reason": "A public post is approved one at a time: no standing permission covers it."}},
            "disclosure": ({"platform_requirement": rule.disclosure_requirement, "status": rule.disclosure_status, "set_by_this_product": rule.disclosure_set_by_product,
                            "advice": "Check the platform's own AI-content toggle on the draft in Postiz before it goes out."} if rule and asset.get("ai_generated") else None),
            "previous_publications": [{"pub_id": r["pub_id"], "mode": r["mode"], "scheduled_for": r["scheduled_for"] or None} for r in notes["previous"]],
            "blocking": list(card.get("blocking") or []), "warnings": sorted(set(list(card.get("warnings") or []) + notes["warnings"])),
            "sendable_as_it_stands": not (card.get("blocking") or [])}


def publication_rows(effect: Effect, typed: Mapping[str, Any]) -> List[Tuple[str, str]]:
    """The same facts as label and value rows (the generic fallback every UI can render)."""
    post, asset = typed["post"], typed["asset"]
    rows = [("Post", str(post["text"])), ("Channel", f"{post['channel']['name']} ({post['channel']['kind']})"),
            ("What happens", typed["what_happens"]), ("File", f"{asset['media_type']}, {asset['bytes']} bytes, exported for {asset['target']}"),
            ("File SHA-256 (what you approve)", str(asset["sha256"])), ("AI label", asset["label"]), ("Made from", ", ".join(asset["sources"]) or "not recorded"),
            ("Authorization", typed["authorization"]["approving"])]
    if post.get("utm"):
        rows.append(("Campaign", ", ".join(f"{k}: {v}" for k, v in sorted(post["utm"].items()))))
    if typed.get("disclosure"):
        rows.append(("Platform AI-content rule (unverified)", f"{typed['disclosure']['platform_requirement']}. {typed['disclosure']['advice']}"))
    if typed["warnings"]:
        rows.append(("Warnings", ", ".join(typed["warnings"])))
    if typed["blocking"]:
        rows.append(("Cannot go as it stands", ", ".join(typed["blocking"])))
    return [r for r in rows if r[1]]
