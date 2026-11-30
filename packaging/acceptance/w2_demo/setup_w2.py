"""Write the throwaway W2 directory for the demonstration: w2.json and secrets.json (mode 0600). Starts nothing.

    python setup_w2.py <W2 dir> <Chatwoot simulator port>

FIXTURE-TESTED setup: both inbox connections point at the Chatwoot SIMULATOR on loopback; the token is synthetic. ``b-inbox`` is a sandbox connection (the WhatsApp channel
works end to end against the simulator); ``b-inbox-live`` is the same simulator declared as a PRODUCTION connection, to show that WhatsApp in production is a person's, not the product's.
"""
import json
import os
import sys

root, port = sys.argv[1], int(sys.argv[2])
os.makedirs(root, mode=0o700, exist_ok=True)
base = f"http://127.0.0.1:{port}"
cfg = {
    "tenant": "local", "approval_ttl_s": 3600,
    "webhook_secrets": {"chatwoot": "demo-chatwoot-secret-0001"},
    "echo_verified": True,                                   # the SIMULATOR returns the marker; a real inbox's behaviour is unverified (docs/integrations/W2.md)
    "owners": {"maria": 12},
    "declared_costs": {"whatsapp": 0, "telegram": 0},        # the owner's own statement of what a service reply costs on a channel the provider meters
    "info_requests": [{"id": "order", "topic_words": ["order", "delivery"], "present_pattern": "\\b\\d{5,}\\b", "ask": "your order number"}],
    "bindings": [
        {"id": "b-inbox", "provider": "chatwoot", "mode": "self_hosted", "credential_ref": "ref/inbox", "holder_kind": "operator", "holder_id": "owner", "environment": "sandbox", "base_url": base},
        {"id": "b-inbox-live", "provider": "chatwoot", "mode": "direct", "credential_ref": "ref/inbox", "holder_kind": "customer", "holder_id": "owner", "environment": "production", "base_url": base},
    ],
    "routes": {"chat.inbox": "b-inbox"},
}
with open(os.path.join(root, "w2.json"), "w") as f:
    json.dump(cfg, f, indent=1)
sp = os.path.join(root, "secrets.json")
fd = os.open(sp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump({"ref/inbox": "cw-demo-token"}, f)
os.chmod(sp, 0o600)
print("w2 dir ready:", root)
