"""Write the throwaway W1 directory for the integration-screens run: w1.json and secrets.json (mode 0600). Starts nothing.

    python setup_int_ui.py <W1 dir> <simulator port>

FIXTURE-TESTED setup: the connections point at the provider SIMULATOR on loopback; the keys are synthetic. One CRM connection and one email connection are
routed; more connections are added through the screens during the run.
"""
import json
import os
import sys

root, port = sys.argv[1], int(sys.argv[2])
os.makedirs(root, mode=0o700, exist_ok=True)
base = f"http://127.0.0.1:{port}"
cfg = {
    "tenant": "local", "approval_ttl_s": 3600,
    "webhook_secrets": {"generic": "demo-form-secret-0001"},
    "bindings": [
        {"id": "b-crm", "provider": "twenty", "mode": "self_hosted", "credential_ref": "ref/crm", "holder_kind": "operator", "holder_id": "owner", "environment": "sandbox", "base_url": base},
        {"id": "b-mail", "provider": "gmail", "mode": "direct", "credential_ref": "ref/mail", "holder_kind": "customer", "holder_id": "owner", "environment": "sandbox", "base_url": base},
    ],
    "routes": {"crm": "b-crm", "messaging.email": "b-mail"},
}
with open(os.path.join(root, "w1.json"), "w") as f:
    json.dump(cfg, f, indent=1)
sp = os.path.join(root, "secrets.json")
fd = os.open(sp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump({"ref/crm": "crm-key", "ref/mail": "mail-key"}, f)
os.chmod(sp, 0o600)
print("dir ready:", root)
