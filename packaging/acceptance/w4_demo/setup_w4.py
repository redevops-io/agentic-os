"""Write the throwaway W4 directory for the demonstration: w1.json (the W4 service) and secrets.json (mode 0600). Starts nothing.

    python setup_w4.py <dir> <provider simulator port> <calendar simulator port>

FIXTURE-TESTED setup: the CRM, the email connection and the calendar point at SIMULATORS on loopback; the keys are synthetic. The service clock is the demonstration clock
(real time plus the seconds in <dir>/clock_offset): the run uses it to let hours pass between two steps. It does not exist in a deployment.
"""
import json
import os
import sys

root, port, cport = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
os.makedirs(root, mode=0o700, exist_ok=True)
base, cbase = f"http://127.0.0.1:{port}", f"http://127.0.0.1:{cport}"
cfg = {
    "tenant": "local", "approval_ttl_s": 3600, "service": "agentic_os.integration.w4_service:W4Service", "demo_clock_file": "clock_offset",
    "webhook_secrets": {"generic": "demo-form-secret-0001", "google_calendar": "demo-channel-token-0001"},
    "bindings": [
        {"id": "b-crm", "provider": "twenty", "mode": "self_hosted", "credential_ref": "ref/crm", "holder_kind": "operator", "holder_id": "owner", "environment": "sandbox", "base_url": base},
        {"id": "b-mail", "provider": "gmail", "mode": "direct", "credential_ref": "ref/mail", "holder_kind": "customer", "holder_id": "owner", "environment": "sandbox", "base_url": base},
        {"id": "b-cal", "provider": "google_calendar", "mode": "direct", "credential_ref": "ref/cal", "holder_kind": "customer", "holder_id": "owner", "environment": "sandbox", "base_url": cbase},
    ],
    "routes": {"crm": "b-crm", "messaging.email": "b-mail", "calendar": "b-cal"},
    "w4": {"days_ahead": 14, "offer_count": 4, "auto_propose": True},
}
with open(os.path.join(root, "w1.json"), "w") as f:
    json.dump(cfg, f, indent=1)
with open(os.path.join(root, "clock_offset"), "w") as f:
    f.write("0")
sp = os.path.join(root, "secrets.json")
fd = os.open(sp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump({"ref/crm": "crm-key", "ref/mail": "mail-key", "ref/cal": "cal-key"}, f)
os.chmod(sp, 0o600)
print("dir ready:", root)
