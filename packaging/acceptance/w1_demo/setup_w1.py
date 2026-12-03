"""Write the throwaway W1 directory for the demonstration: w1.json and secrets.json (mode 0600). Starts nothing.

    python setup_w1.py <W1 dir> <simulator port>

FIXTURE-TESTED setup: both connections point at the provider SIMULATOR on loopback; the keys are synthetic; the Meta lead read is a table here.
"""
import json
import os
import sys

root, port = sys.argv[1], int(sys.argv[2])
os.makedirs(root, mode=0o700, exist_ok=True)
base = f"http://127.0.0.1:{port}"
cfg = {
    "tenant": "local",
    "approval_ttl_s": 3600,
    "webhook_secrets": {"generic": "demo-form-secret-0001", "meta": "demo-meta-secret-0001"},
    "webhook_verify_tokens": {"meta": "demo-verify-token"},
    "bindings": [
        {"id": "b-crm", "provider": "twenty", "mode": "self_hosted", "credential_ref": "ref/crm", "holder_kind": "operator", "holder_id": "owner", "environment": "sandbox", "base_url": base},
        {"id": "b-mail", "provider": "gmail", "mode": "direct", "credential_ref": "ref/mail", "holder_kind": "customer", "holder_id": "owner", "environment": "sandbox", "base_url": base},
    ],
    "routes": {"crm": "b-crm", "messaging.email": "b-mail"},
    # the simulated Meta Lead Retrieval read: leadgen id -> the lead (a real deployment reads the Graph API; not available here)
    "meta_leads": {"lg-demo-1": {"field_data": [{"name": "email", "values": ["meta.lead@example.invalid"]}, {"name": "full_name", "values": ["Mina Example"]},
                                                {"name": "phone", "values": ["+15550100077"]}, {"name": "budget", "values": [8000]}, {"name": "postcode", "values": ["AB1 2CD"]}],
                                 "consent": {"email": ["service", "sales_followup"]}, "utm": {"utm_source": "meta_lead_ads", "utm_campaign": "launch"}}},
}
with open(os.path.join(root, "w1.json"), "w") as f:
    json.dump(cfg, f, indent=1)
sp = os.path.join(root, "secrets.json")
fd = os.open(sp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump({"ref/crm": "crm-key", "ref/mail": "mail-key"}, f)
os.chmod(sp, 0o600)
print("w1 dir ready:", root)
