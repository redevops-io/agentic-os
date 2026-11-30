"""The webhook receiver of workflow W2 (Chatwoot) for an installed (desktop) deployment: the REAL webhook route and the real durable inbox, in a process of their own.

The installed app's capability gate admits only the person's own session, so a provider's signed POST cannot reach it. This process serves
``GET|POST /api/webhooks/{provider}`` (``webhook_route.mount``) over the SAME inbox file the app reads (``<W2 dir>/webhooks.db``): a delivery is verified,
deduplicated and committed here, and the app's worker consumes it. Run it where the provider can reach it (behind your own tunnel or reverse proxy);
this module binds loopback only unless told otherwise.

    python -m agentic_os.integration.w2_receiver <W2 dir> <port>
"""
from __future__ import annotations

import json
import os
import sys


def build(root: str):
    from fastapi import FastAPI   # noqa: PLC0415
    from .durable_inbox import DurableEventInbox   # noqa: PLC0415
    from .webhook_route import mount   # noqa: PLC0415
    cfg = json.load(open(os.path.join(root, "w2.json")))
    inbox = DurableEventInbox(os.path.join(root, "webhooks.db"), secrets=dict(cfg.get("webhook_secrets") or {}))
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    mount(app, inbox, verify_tokens=dict(cfg.get("webhook_verify_tokens") or {}))
    return app


def main(argv) -> int:
    import uvicorn   # noqa: PLC0415
    root, port = argv[0], int(argv[1])
    uvicorn.run(build(root), host=argv[2] if len(argv) > 2 else "127.0.0.1", port=port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
