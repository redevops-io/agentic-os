"""W3 (a generated file, a person's approval of its bytes, a Postiz post, a lead) as a part of the installed app, mounted next to W1.

Opt-in: ``AGENTIC_OS_W3_DIR`` names a directory that holds ``w3.json``. Nothing is mounted without it, and W3 needs W1 (``AGENTIC_OS_W1_DIR``): a post is an effect of the
same outbound boundary, with the same approvals, kill switch, bindings and receipts, so it is built over the W1 service's stores rather than beside them. Without W1 the
state route says so (``needs_w1``) instead of pretending.

``w3.json``::

    {"tenant": "local",                                   # default: the W1 tenant
     "vibexgen": {"url": "http://127.0.0.1:8250", "control_token_ref": "ref/vx-control", "download_token_ref": "ref/vx-download"},
     "postiz": {"binding": {"id": "b-pub", "provider": "postiz", "mode": "self_hosted", "credential_ref": "ref/postiz", "base_url": "http://127.0.0.1:4200/public/v1"}},
     "route": "b-pub"}                                    # the connection the "social.publish" role uses

The secrets are those of the W1 service (``secrets.json`` in its directory, the local profile's stand-in for a credential broker); ``w3.json`` holds references only.

What the person sees (no demo data, no screen of its own): the posts waiting for them on the Approvals screen (the typed card ``aos.approval-card/publication/v1``), the
descriptors, roles and the "Posts" timeline of the generic integration screens, and ``GET /api/integrations/w3/state``, which says what is connected and what could not be
asked ("cannot tell" is a state, never "fine").

Sidekick (``acquisition.media_create``, ``acquisition.media_edit``, ``acquisition.media_show``) works through :class:`MediaDesk`: it shapes a request from the person's
instruction and their own context entries (recorded as the file's provenance and shown on the approval), edits an existing file with deterministic steps, and shows files
with where they came from. Making a file with a model is a governed write (a person approves the exact request); posting is W3's own approval of the exact bytes.
"""
# No ``from __future__ import annotations``: FastAPI resolves the route handlers' annotations from the enclosing scope.
import hashlib
import json
import os
import re
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from agentic_os.agent_gateway import publishing_capabilities
from agentic_os.governed_writes import media
from agentic_os.governed_writes.apps import NotApplied, OutcomeUnknown
from runtime_contracts.integration import ConnectivityBinding

from .publishing import OperatorAssetSource, PublicationLedger, PublishingPolicy, channel_lister, postiz_adapter_factory
from .w3 import SOURCE, PublicationApprovalSource, PublishingService

ENV_DIR = "AGENTIC_OS_W3_DIR"
CONFIG = "w3.json"
PERMISSIONS = ("social.publish",)
SERVICE_SUBJECTS = ("mission:w3",)
GRANTS = (("social.*", 2),)
CONTEXT_KINDS = ("note", "objective", "preference", "term")      # what of the person's context shapes a request (a rule or a convention is applied by the workflow that reads it)
MAX_CONTEXT_ENTRIES, MAX_CONTEXT_CHARS = 8, 400


# ═══ the service ═════════════════════════════════════════════════════════════════════════════════════
class W3Mount:
    """The W3 pieces built over a W1 service, and what the installed app asks of them."""

    def __init__(self, w1: Any, root: str, cfg: Mapping[str, Any], *, clock: Callable[[], float] = time.time, transport: Any = None, postiz_transport: Any = None) -> None:
        self.w1, self.root, self.cfg, self.clock = w1, root, dict(cfg), clock
        self.tenant = str(cfg.get("tenant") or w1.tenant)
        self.permissions, self.service_subjects, self.grants = PERMISSIONS, SERVICE_SUBJECTS, GRANTS
        vx = dict(cfg.get("vibexgen") or {})
        self.operator: Optional[media.VibexgenOperator] = None
        if vx.get("url"):
            self.operator = media.VibexgenOperator(str(vx["url"]).rstrip("/"), w1.secrets.get(str(vx.get("control_token_ref", ""))) or "",
                                                   w1.secrets.get(str(vx.get("download_token_ref", ""))) or "", transport=transport,
                                                   timeout=float(cfg.get("media_timeout_s", 600)))
        pz = (cfg.get("postiz") or {}).get("binding")
        if pz:
            b = ConnectivityBinding(binding_id=pz["id"], tenant=self.tenant, provider=pz["provider"], mode=_mode(pz["mode"]), credential_ref=pz["credential_ref"],
                                    holder_kind=_holder(pz.get("holder_kind", "operator")), holder_id=pz.get("holder_id", "owner"), environment=_env(pz.get("environment", "sandbox")),
                                    base_url=pz.get("base_url", ""), cost_model_ref=pz.get("cost_model_ref", ""))
            if w1.bindings.get(self.tenant, b.binding_id) is None:
                w1.bindings.put(b, actor="setup")
        route = str(cfg.get("route") or (pz or {}).get("id") or "")
        if route and not w1.w1.route(self.tenant, "social.publish"):
            w1.w1.set_route(self.tenant, "social.publish", route, actor="setup")
        base_url = str(((pz or {}).get("base_url") or ""))
        self.assets = OperatorAssetSource(self.operator) if self.operator is not None else _NoMedia()
        self.pubs = PublicationLedger(os.path.join(root, "publications.db"), clock=clock)
        self.policy = PublishingPolicy(self.assets, channel_lister(w1.bindings, w1.secrets, base_url=base_url, transport=postiz_transport), clock=clock, ledger=self.pubs)
        self.policy.install(w1.boundary)
        w1.adapters["postiz"] = postiz_adapter_factory(w1.mint, assets=self.assets, base_url=base_url, transport=postiz_transport, clock=clock)
        from agentic_os.agent_gateway.contracts import ApprovalPolicy   # noqa: PLC0415
        publishing_capabilities.register(w1.registry, w1.boundary, approval_policy=ApprovalPolicy.MANDATORY)       # as W1's own: the boundary decides, the gateway does not wave a post through
        self.service = PublishingService(w1, policy=self.policy, ledger=self.pubs, call=w1.caller, w1=w1.w1, tenant=self.tenant, clock=clock,
                                         idempotency_path=os.path.join(root, "ui_idempotency.db"))
        self.ledger = media.Ledger(root, clock)
        self.desk = MediaDesk(self)
        w1.attach(self)

    @staticmethod
    def owns(effect: Any) -> bool:
        """A post (a ``content.publish`` effect that names a file) is W3's: it has its own typed card."""
        from .publishing import OPERATION   # noqa: PLC0415
        return effect.operation == OPERATION and "asset" in effect.payload

    # ── what W1's hub asks of an extension ────────────────────────────────────────────────────────────
    def roles(self) -> List[Dict[str, Any]]:
        return self.service.roles()

    @property
    def timelines(self) -> Dict[str, Any]:
        return self.service.timelines

    def queued_for(self, role: str, binding_id: str) -> List[Dict[str, Any]]:
        return self.service.queued_for(role, binding_id) if role == "social.publish" else []

    def capability_descriptors(self) -> List[Dict[str, Any]]:
        from agentic_os.agent_gateway import publishing_capabilities as pc   # noqa: PLC0415
        from .w3 import CAPABILITY_LABELS   # noqa: PLC0415
        roles = self.roles()
        return [{"id": m.name, "label": CAPABILITY_LABELS[m.name][0], "summary": m.description.split(". ")[0], "effect": "publication", "approval": "mandatory", "card": "publication",
                 "standing_authority": None, "roles": [r["id"] for r in roles if m.name in r["capabilities"]]} for m in pc.MANIFESTS]

    @property
    def approval_source(self) -> PublicationApprovalSource:
        return self.service.approval_source

    # ── what is connected, said honestly ──────────────────────────────────────────────────────────────
    def state(self) -> Dict[str, Any]:
        """A person's view of the connection. Every part that could not be asked is ``cannot_tell`` with the reason, never ``ok``."""
        svc, t = self.service, self.tenant
        out: Dict[str, Any] = {"schema": "aos.w3-state/v1", "tenant": t}
        out["media_service"] = self._media_state()
        route = self.w1.w1.route(t, "social.publish")
        out["publishing_connection"] = {"route": route or None, "state": "not_configured" if not route else "set"}
        if route:
            try:
                chans = list(self.policy.channels(t, route))
                out["publishing_connection"].update(state="ok", channels=[{"id": str(c.get("id")), "name": str(c.get("name") or ""), "kind": str(c.get("identifier") or c.get("kind") or ""),
                                                                           "disabled": bool(c.get("disabled"))} for c in chans])
            except (NotApplied, OutcomeUnknown) as e:
                out["publishing_connection"].update(state="cannot_tell", reason=str(e)[:200])
            except Exception as e:  # noqa: BLE001
                out["publishing_connection"].update(state="cannot_tell", reason=f"{type(e).__name__}")
        out["waiting_for_you"] = len([p for p in self.w1.approvals.pending(t) if p["operation"] == "content.publish"])
        att = svc.attribution()
        out["publications"] = att["publications"]
        out["leads"] = {"total": att["leads"], "unattributed": len(att["unattributed_leads"]), "by_source": att["by_source"]}
        out["halted"] = bool(self.w1.approvals.halted(t))
        return out

    def _media_state(self) -> Dict[str, Any]:
        if self.operator is None:
            return {"state": "not_configured", "reason": "w3.json names no media service (vibexgen.url)"}
        try:
            h = self.operator.health()
        except (NotApplied, OutcomeUnknown) as e:
            return {"state": "cannot_tell", "reason": str(e)[:200]}
        except Exception as e:  # noqa: BLE001
            return {"state": "cannot_tell", "reason": f"the media service could not be asked ({type(e).__name__})"}
        ff = h.get("ffmpeg") if isinstance(h, dict) else None
        st = {"state": "ok", "image_backend": (h or {}).get("image_backend"), "video_backend": (h or {}).get("video_backend"), "ffmpeg": ff}
        if not isinstance(ff, dict):
            st.update(state="cannot_tell", reason="the media service does not say whether it has an ffmpeg (an older service)")
        elif not ff.get("can_label"):
            st.update(state="limited", reason=ff.get("reason") or "no ffmpeg that can burn the AI label in: a file a model had a part in cannot be exported")
        elif not ff.get("can_export"):
            st.update(state="limited", reason=ff.get("reason") or "no ffmpeg that can write H.264: nothing can be exported")
        return st

    def close(self) -> None:
        try:
            self.pubs.close()
        except Exception:  # noqa: BLE001
            pass


class _NoMedia:
    """No media service is configured: every question is "cannot tell" (never "no such file")."""

    def describe(self, tenant: str, asset_id: str) -> Any:
        raise NotApplied("no media service is configured (w3.json: vibexgen.url)")

    def fetch(self, tenant: str, asset_id: str) -> bytes:
        raise NotApplied("no media service is configured (w3.json: vibexgen.url)")


def _mode(v: str) -> Any:
    from runtime_contracts.integration import ConnectivityMode   # noqa: PLC0415
    return ConnectivityMode(v)


def _holder(v: str) -> Any:
    from runtime_contracts.integration import HolderKind   # noqa: PLC0415
    return HolderKind(v)


def _env(v: str) -> Any:
    from runtime_contracts.integration import Environment   # noqa: PLC0415
    return Environment(v)


# ═══ the desk: what Sidekick does with media ═════════════════════════════════════════════════════════
class MediaDesk:
    """Create, edit and show files, with the person's context as provenance. Holds no approval: making a file with a model goes through the governed-write gate (a person
    approves that exact request), posting through W3's approval of the exact bytes. Editing with deterministic steps and showing a file spend nothing and publish nothing."""

    def __init__(self, mount: W3Mount) -> None:
        self.m, self.writes, self.context_store = mount, None, None

    def bind(self, *, writes: Any = None, context_store: Any = None) -> "MediaDesk":
        self.writes, self.context_store = writes, context_store
        return self

    # ── the person's own context, as provenance ──────────────────────────────────────────────────────
    def context(self, entry_ids: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
        """The entries that shape a request: those named, else the enabled notes, objectives, preferences and terms that apply everywhere or to the content workflow. Each is
        returned with what identifies it (id, kind, key, version, SHA-256 of its text) and the words used; a disabled or deleted entry is never read."""
        store = self.context_store
        if store is None or not getattr(store, "usable", False):
            return []
        rows = []
        for e in store.list(enabled=True):
            if entry_ids is not None and e.id not in entry_ids:
                continue
            if entry_ids is None and (e.kind not in CONTEXT_KINDS or (e.level != "global" and e.ref not in ("content", "acquisition.media_create"))):
                continue
            words = (e.text or (e.value if isinstance(e.value, str) else json.dumps(e.value, sort_keys=True))).strip()[:MAX_CONTEXT_CHARS]
            if words:
                rows.append({"id": e.id, "kind": e.kind, "key": e.key, "version": e.version, "sha256": hashlib.sha256(words.encode()).hexdigest(), "words": words})
        return rows[:MAX_CONTEXT_ENTRIES]

    @staticmethod
    def shape(instruction: str, entries: Sequence[Mapping[str, Any]]) -> str:
        """The request as it will be sent: the instruction first, then what the person's own entries say, labelled, so a reader of the approval can see what shaped it."""
        text = " ".join(str(instruction).split())
        if not entries:
            return text
        return text + "\n\nContext the person gave: " + " | ".join(f"[{e['kind']}] {e['words']}" for e in entries)

    # ── create ───────────────────────────────────────────────────────────────────────────────────────
    def request_generation(self, instruction: str, *, kind: str = "image", requester: str, key: str, entry_ids: Optional[Sequence[str]] = None,
                           **opts: Any) -> Dict[str, Any]:
        """PROPOSE a generation: nothing runs until a person approves exactly this request. Returns the governed-write request (its card is on the Approvals screen)."""
        if self.writes is None:
            return {"state": "unavailable", "reason": "making a file with a model needs the governed-writes service (AGENTIC_OS_WRITES_DIR), which is not mounted here"}
        if not str(instruction).strip():
            return {"state": "refused", "reason": "an instruction is required"}
        entries = self.context(entry_ids)
        inputs = {"kind": kind, "prompt": self.shape(instruction, entries), **{k: v for k, v in opts.items() if v is not None}}
        from agentic_os.governed_writes.service import WriteError   # noqa: PLC0415
        try:
            asked = self.writes.request(tenant=self.m.tenant, requester=requester, action="media.request_generate", inputs=inputs, idempotency_key=key)
        except WriteError as e:
            return {"state": "refused", "code": e.code, "reason": str(e)[:300]}
        return {**asked, "context_used": [{k: e[k] for k in ("id", "kind", "key", "version", "sha256")} for e in entries], "prompt_sha256": hashlib.sha256(inputs["prompt"].encode()).hexdigest()}

    def collect(self, request_id: str, *, context_used: Sequence[Mapping[str, Any]] = ()) -> Dict[str, Any]:
        """What became of a proposed generation. When it made a file, the file is recorded as this tenant's, with the context entries that shaped it."""
        got = self.writes.get(request_id, tenant=self.m.tenant) if self.writes is not None else None
        if got is None:
            return {"state": "unknown"}
        record = got.get("record") or ""
        if got.get("state") not in ("done", "executed", "verified") and not record:
            return {"state": got.get("state"), "note": got.get("note")}
        raw = media.asset_id(str(record)) if re.match(media.PUBLIC_ASSET, str(record)) else None
        if raw:
            self.m.ledger.record(self.m.tenant, {"asset": raw, "how": "generate", "by": got.get("requester"), "ai_generated": True, "parents": [], "context": list(context_used),
                                                 "request_id": request_id})
        return {"state": got.get("state"), "asset": str(record) or None}

    # ── edit and export ──────────────────────────────────────────────────────────────────────────────
    def _invoke(self, capability: str, inputs: Mapping[str, Any], key: str) -> Dict[str, Any]:
        if self.m.operator is None:
            raise NotApplied("no media service is configured (w3.json: vibexgen.url)")
        return self.m.operator.invoke(capability, {**inputs, "_tenant": self.m.tenant}, key)

    def edit(self, asset: str, instruction: str, *, key: str) -> Dict[str, Any]:
        """A deterministic edit asked for in words (trim, caption, resize): ffmpeg, never a model. Gives a new file; the old one is not touched."""
        raw = media.asset_id(asset)
        out = self._invoke("visual.edit", {"asset": raw, "instruction": instruction}, key)
        arts = out.get("artifacts") or []
        if out.get("status") != "ok" or not arts:
            return {"state": "refused", "reason": str(out.get("error") or out.get("status"))[:300]}
        self.m.ledger.record(self.m.tenant, {**arts[0], "how": "compose", "by": "sidekick", "ai_generated": None, "parents": [raw], "instruction_sha256": hashlib.sha256(instruction.encode()).hexdigest()})
        return {"state": "done", "asset": media.public_id(arts[0]["asset"])}

    def export(self, asset: str, target: str, *, key: str, brand_mark: Optional[str] = None) -> Dict[str, Any]:
        """The final file for one platform; the AI label is burned in by the media service when a model had a part in the file, and a service that cannot burn it refuses."""
        from .publishing import asset_from_visual_export   # noqa: PLC0415
        raw = media.asset_id(asset)
        inputs: Dict[str, Any] = {"asset": raw, "target": target}
        if brand_mark:
            inputs["brand_mark"] = brand_mark
        out = self._invoke("visual.export", inputs, key)
        if out.get("status") != "ok":
            return {"state": "refused", "reason": str(out.get("error") or out.get("status"))[:300]}
        info = asset_from_visual_export(out, self.m.tenant, self.m.ledger, by="sidekick")
        return {"state": "done", "asset": info.asset_id, "sha256": info.sha256, "target": info.target, "ai_generated": info.ai_generated, "ai_label": info.ai_label}

    # ── show ─────────────────────────────────────────────────────────────────────────────────────────
    def show(self, limit: int = 20) -> Dict[str, Any]:
        """This tenant's files with their provenance, each read from the media service now (a file the service cannot be asked about is listed as such)."""
        out = []
        for e in self.m.ledger.list(self.m.tenant, limit=limit):
            row: Dict[str, Any] = {"asset": media.public_id(e["asset"]), "how": e.get("how"), "recorded_context": e.get("context") or []}
            try:
                d = self.m.operator.describe(e["asset"], tenant=self.m.tenant) if self.m.operator is not None else None
            except (NotApplied, OutcomeUnknown) as ex:
                row.update(state="cannot_tell", reason=str(ex)[:160])
            else:
                if d is None:
                    row.update(state="gone", reason="the media service has no such file of yours")
                else:
                    row.update(state="ok", kind=d["kind"], media_type=d["media_type"], bytes=d["bytes"], sha256=d["sha256"], ai_generated=d["ai_generated"],
                               ai_label=d["ai_label"]["verified"], export=d["export"], model=d["provenance"].get("model"), tool_versions=d["provenance"].get("tool_versions"),
                               encoder=(d["provenance"].get("ffmpeg") or {}).get("encoder"), lineage=[x["asset_id"] for x in d["provenance"].get("lineage", [])],
                               created_at=d.get("created_at"))
            out.append(row)
        return {"assets": out}


# ═══ Sidekick capabilities ═══════════════════════════════════════════════════════════════════════════
def descriptors() -> Tuple[Any, ...]:
    from agentic_os.sidekick.capability import CapabilityDomain as DOM, Maturity as M, SidekickCapability   # noqa: PLC0415
    return (
        SidekickCapability("acquisition.media_create", DOM.ACQUISITION,
                           summary="Make a picture or a clip from the person's instruction and their own context, for a post. The person approves the exact request before anything is made; "
                                   "the file is labelled as AI-generated when a model made it.",
                           intents=("make a post image", "create an image for a post", "create a video for social media", "make content for instagram", "generate a picture from my instructions"),
                           required_inputs=("instruction",), optional_inputs=("kind", "context_entries"), produced_artifacts=("MediaAsset",),
                           candidate_actions=("propose_generation",), authority_requirements=("person.approves_generation",),
                           verification_contract="the request is a governed write: the person approves its exact text; the file's record names the entries that shaped it",
                           maturity=M.L1_INTERNAL, status="PARTIAL", code_ref="agentic_os/integration/w3_service.py"),
        SidekickCapability("acquisition.media_edit", DOM.ACQUISITION,
                           summary="Edit one of the person's existing files with deterministic steps (trim, caption, resize) and export it for a platform with the AI label burned in where due.",
                           intents=("trim this video", "caption this clip", "edit my reel", "add the ai label", "export for instagram"),
                           required_inputs=("asset", "instruction"), optional_inputs=("target",), produced_artifacts=("MediaAsset",), candidate_actions=("edit", "export"),
                           authority_requirements=("none: no model, nothing leaves, nothing is published",),
                           verification_contract="the new file is described by the media service (size, SHA-256, label, lineage) before anything can use it",
                           maturity=M.L1_INTERNAL, status="PARTIAL", code_ref="agentic_os/integration/w3_service.py"),
        SidekickCapability("acquisition.media_show", DOM.ACQUISITION,
                           summary="Show the person's media files with where each came from: model and licence, instruction, the entries that shaped it, tool versions, label and SHA-256.",
                           intents=("show my media", "list my assets", "where did this image come from", "show provenance of my files"),
                           optional_inputs=("limit",), produced_artifacts=("MediaAssetList",), candidate_actions=("show",), authority_requirements=("none: read only",),
                           verification_contract="each file is read from the media service at the moment of asking; one it cannot be asked about is listed as unknown, never as fine",
                           maturity=M.L1_INTERNAL, status="PARTIAL", code_ref="agentic_os/integration/w3_service.py"),
    )


def register_capabilities(registry: Any) -> bool:
    """Make the three capabilities discoverable. Idempotent. Done only when W3 is configured."""
    for d in descriptors():
        if registry.get(d.capability_id) is None:
            registry.register(d)
    return True


def bind_capabilities(registry: Any, mount: W3Mount, *, requester: str = "sidekick:person:owner") -> None:
    desk, counter = mount.desk, iter(range(1, 10 ** 9))

    def key(prefix: str, *parts: Any) -> str:
        return f"{prefix}:{hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:24]}"

    def create(instruction: str = "", kind: str = "image", context_entries: Optional[Sequence[str]] = None, **_: Any) -> Dict[str, Any]:
        return desk.request_generation(instruction, kind=kind, requester=requester, key=key("gen", instruction, kind, context_entries), entry_ids=context_entries)

    def edit(asset: str = "", instruction: str = "", target: Optional[str] = None, **_: Any) -> Dict[str, Any]:
        done = desk.edit(asset, instruction, key=key("edit", asset, instruction))
        if target and done.get("state") == "done":
            return {**done, "export": desk.export(done["asset"], target, key=key("exp", done["asset"], target))}
        return done

    def show(limit: int = 20, **_: Any) -> Dict[str, Any]:
        return desk.show(int(limit))
    for cid, h in (("acquisition.media_create", create), ("acquisition.media_edit", edit), ("acquisition.media_show", show)):
        registry.bind(cid, h)


# ═══ routes and wiring ═══════════════════════════════════════════════════════════════════════════════
def mount(app: Any, w3: W3Mount, require_person: Callable[[Any], Any]) -> Dict[str, Any]:
    from fastapi import Body, HTTPException, Request   # noqa: PLC0415
    from agentic_os.app_kit.route_authz import RoutePolicy   # noqa: PLC0415
    why = "only the person who opened the installed app from its launcher: the session the local gate validated"
    policies: Dict[str, Any] = {}

    @app.get("/api/integrations/w3/state")
    def _state(request: Request) -> Dict[str, Any]:
        require_person(request)
        return w3.state()

    @app.get("/api/integrations/w3/assets")
    def _assets(request: Request, limit: int = 20) -> Dict[str, Any]:
        require_person(request)
        return w3.desk.show(max(1, min(int(limit), 50)))

    @app.post("/api/integrations/w3/propose")
    def _propose(request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        """A person proposes one post for a file. Nothing is posted: the approval card is what comes of it, and the person's approval of those exact bytes is a separate decision."""
        require_person(request)
        need = {"mode", "binding_id", "asset", "channel_ref", "text"}
        if set(body) - (need | {"scheduled_for", "link", "campaign", "utm"}) or need - set(body) or not isinstance(body.get("asset"), dict):
            raise HTTPException(422, {"error": "invalid", "detail": "body: {mode: draft|schedule, binding_id, asset: {asset_id, sha256}, channel_ref, text, scheduled_for?, link?, campaign?}"})
        try:
            p = w3.service.propose(str(body["mode"]), binding_id=str(body["binding_id"]), asset=dict(body["asset"]), channel_ref=str(body["channel_ref"]), text=str(body["text"]),
                                   scheduled_for=str(body.get("scheduled_for") or ""), link=str(body.get("link") or ""), campaign=str(body.get("campaign") or ""),
                                   utm=body.get("utm") or None, protocol="local", subject="sidekick:person:owner")
        except ValueError as e:
            raise HTTPException(422, {"error": "invalid", "detail": str(e)}) from None
        return {"publication": p.pub_id, "effect_id": p.effect_id, "state": p.state, "code": p.code, "link": p.link, "approval_card": f"/api/approvals/publishing/{p.effect_id}"}
    policies["POST /api/integrations/w3/propose"] = RoutePolicy("w3.propose", "human_only", permission="writes:decide", rationale=why)
    return policies


def load_config(root: str) -> Dict[str, Any]:
    return json.load(open(os.path.join(root, CONFIG)))


def configured(env: Optional[Mapping[str, str]] = None) -> bool:
    env = os.environ if env is None else env
    root = (env.get(ENV_DIR) or "").strip()
    return bool(root) and os.path.exists(os.path.join(root, CONFIG))


def install_from_env(app: Any, *, w1: Any, center: Any, require_person: Callable[[Any], Any], registry: Any = None, writes: Any = None, context_store: Any = None,
                     env: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """Opt-in wiring (``AGENTIC_OS_W3_DIR``). Returns the route policies to merge, ``{}`` when W3 is not configured or has no W1 to stand on (the state route then says why)."""
    env = os.environ if env is None else env
    root = (env.get(ENV_DIR) or "").strip()
    if not root or not os.path.exists(os.path.join(root, CONFIG)):
        return {}
    if w1 is None:
        _needs_w1(app, require_person)
        return {}
    w3 = W3Mount(w1, root, load_config(root))
    app.state.w3 = w3
    if center is not None:
        center.sources[SOURCE] = w3.approval_source
    w3.desk.bind(writes=writes if writes is not None else getattr(app.state, "governed_writes", None), context_store=context_store)
    if registry is not None:
        register_capabilities(registry)
        bind_capabilities(registry, w3)
    return mount(app, w3, require_person)


def _needs_w1(app: Any, require_person: Callable[[Any], Any]) -> None:
    from fastapi import Request   # noqa: PLC0415

    @app.get("/api/integrations/w3/state")
    def _state(request: Request) -> Dict[str, Any]:
        require_person(request)
        return {"schema": "aos.w3-state/v1", "state": "needs_w1", "reason": "publishing runs over the lead workflow's outbound boundary: set AGENTIC_OS_W1_DIR as well"}
