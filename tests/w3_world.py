"""A W3 world: the W1 world (outbound boundary, webhook inbox, leads) plus a Postiz simulator, an asset source, the publishing policy and the publishing capabilities.
FIXTURE-TESTED: the Postiz is ``integration.sim_postiz`` (SQLite, no network); the media service is a ``MockTransport`` fake; nothing is published anywhere.

Not a test module (no ``test_`` prefix); imported by ``test_w3_*``.
"""
from __future__ import annotations

import hashlib
import os
from typing import Any, Dict, Mapping, Optional

from agentic_os.agent_gateway import publishing_capabilities
from agentic_os.governed_writes import media
from agentic_os.integration.publishing import (
    MemoryAssetSource, PublicationLedger, PublishingPolicy, channel_lister, idempotency_key_for, postiz_adapter_factory, publication_id, tag_link,
)
from agentic_os.integration.outbound import Refused
from agentic_os.integration.provider_status import ProviderStatusService
from agentic_os.integration.sim_postiz import BASE, PostizSim
from agentic_os.integration.w3 import PublishingService
from tests.outbound_world import GRANTS, T
from tests.w1_world import W1World

POSTIZ_KEY = "sim-key-pub"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(64)) * 8                  # a synthetic file; the bytes are what matter
MP4 = b"\x00\x00\x00\x18ftypmp42" + bytes(range(256)) * 4


class W3World(W1World):
    def __init__(self, root: Any, clock=None, *, assets: Optional[Any] = None, **kw: Any) -> None:
        super().__init__(root, clock, **kw)
        r = lambda n: os.path.join(self.root, n)            # noqa: E731
        self.postiz = PostizSim(r("postiz.db"), clock=self.clock)
        self.postiz.add_credential(POSTIZ_KEY)
        for cid, name, ident, dis in (("ig1", "Brand IG", "instagram", False), ("tt1", "Brand TikTok", "tiktok", False), ("yt1", "Brand YouTube", "youtube", False),
                                      ("li1", "Brand LinkedIn", "linkedin-page", False), ("off1", "Old IG", "instagram", True)):
            self.postiz.add_channel(cid, name, ident, disabled=dis)
        self.assets = assets if assets is not None else MemoryAssetSource()
        self.pubs = PublicationLedger(r("publications.db"), clock=self.clock)
        self.pub_policy = PublishingPolicy(self.assets, channel_lister(self.bindings, self.secrets, base_url=BASE, transport=self.postiz.transport()), clock=self.clock, ledger=self.pubs)
        self.pub_policy.install(self.boundary)
        self.adapters["postiz"] = postiz_adapter_factory(self.mint, assets=self.assets, base_url=BASE, transport=self.postiz.transport(), clock=self.clock)
        publishing_capabilities.register(self.registry, self.boundary)
        for subject in ("sidekick:person:owner", "mission:w3", "worker:w1", "scheduler:w1", "mission:w1"):
            GRANTS.setdefault(subject, set()).add("social.publish")
        self.tenant = T
        self.status = ProviderStatusService(r("integration_status.db"), self.bindings, self.secrets, standing=self.standing, clock=self.clock)
        self.svc = PublishingService(self, policy=self.pub_policy, ledger=self.pubs, call=self.caller, w1=self.w1, tenant=T, clock=self.clock, idempotency_path=r("ui_idempotency.db"))

    # ── data ─────────────────────────────────────────────────────────────────────────────────────────
    def asset(self, name: str = "a1", data: bytes = PNG, *, media_type: str = "image/png", target: str = "instagram_post", ai: bool = True, label: str = "burn",
              sources=()) -> Dict[str, str]:
        """A file in the asset source; returns the ``asset`` argument that names it (id and SHA-256)."""
        aid = media.public_id(hashlib.sha256(name.encode()).hexdigest()[:32])
        info = self.assets.put(T, aid, data, media_type=media_type, target=target, ai_generated=ai, ai_label=label if ai else "", sources=sources)
        return {"asset_id": aid, "sha256": info.sha256}

    def when(self, days: float = 5.0) -> str:
        import datetime as _dt
        return _dt.datetime.fromtimestamp(self.clock.t + days * 86400, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def pargs(self, mode: str = "schedule", *, asset: Optional[Mapping[str, str]] = None, channel: str = "ig1", text: str = "We shipped v2 today.", when: Optional[str] = None,
              binding: str = "b-pub", **kw: Any) -> Dict[str, Any]:
        asset = asset or self.asset()
        when = when if when is not None else (self.when() if mode == "schedule" else "")
        try:
            key = idempotency_key_for(T, binding, mode, asset["sha256"], channel, when)
        except Refused:                                           # a time no key can be derived from: the call is refused for the time, whatever key it carries
            key = "k-unkeyable-time"
        a: Dict[str, Any] = dict(binding_id=binding, text=text, channel_ref=channel, asset=dict(asset), idempotency_key=key)
        if mode == "schedule":
            a["scheduled_for"] = when
        a.update(kw)
        return a

    def publish(self, mode: str, args: Mapping[str, Any], **kw: Any) -> Any:
        return self.call(f"social.post.{mode}", args, **kw)

    def run_to_end(self, mode: str, args: Mapping[str, Any], **kw: Any) -> Any:
        """propose -> a person approves -> the same call again executes it."""
        first = self.publish(mode, args, **kw)
        if first.status.value == "pending_approval":
            self.approve(args)
            return self.publish(mode, args, **kw)
        return first

    def pub_id(self, args: Mapping[str, Any]) -> str:
        return publication_id(str(args["idempotency_key"]))

    def link(self, args_or_id: Any, base: str = "https://example.invalid/launch", source: str = "instagram") -> str:
        pid = args_or_id if isinstance(args_or_id, str) else self.pub_id(args_or_id)
        return tag_link(base, utm_source=source, utm_medium="social", utm_campaign="launch", utm_content=pid)
