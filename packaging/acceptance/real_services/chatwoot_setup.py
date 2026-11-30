"""Seed a FRESH throwaway Chatwoot (account, administrator, API-channel inbox, account webhook) through its own models, and write the state the harness needs.

    python chatwoot_setup.py <state dir> <chatwoot port> <receiver port>

Chatwoot has no sign-up path for a first account here (ENABLE_ACCOUNT_SIGNUP is false in the compose file), so this is the supported way for a self-hosted
install: ``rails runner`` in the container of THIS project (``aosreal-cw-rails-1``). Credentials are generated here and written only to ``<state dir>/chatwoot.json`` (0600).
"""
import json
import os
import secrets
import subprocess
import sys
import urllib.request

state_dir, port, hook_port = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
here = os.path.dirname(os.path.abspath(__file__))
C = "aosreal-cw-rails-1"
pw = "Aa1!" + secrets.token_hex(10)
subprocess.run(["docker", "cp", os.path.join(here, "chatwoot_seed.rb"), f"{C}:/tmp/chatwoot_seed.rb"], check=True, capture_output=True)
r = subprocess.run(["docker", "exec", "-e", f"QA_PW={pw}", "-e", f"INBOX_HOOK=http://host.docker.internal:{hook_port}/inbox", "-e", f"ACCOUNT_HOOK=http://host.docker.internal:{hook_port}/account",
                    C, "bundle", "exec", "rails", "runner", "/tmp/chatwoot_seed.rb"], capture_output=True, text=True, timeout=300)
line = next((l for l in reversed(r.stdout.splitlines()) if l.startswith("{")), "")
if r.returncode != 0 or not line:
    sys.exit("could not seed the throwaway Chatwoot: " + (r.stderr or r.stdout)[-300:])
seed = json.loads(line)
version = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/api", timeout=30)).get("version", "")
state = {"base_url": f"http://127.0.0.1:{port}", "port": port, "hook_port": hook_port, "version": version, "image": os.environ.get("CHATWOOT_IMAGE", "chatwoot/chatwoot:v4.19.1"),
         "services": ["rails", "sidekiq", "postgres(pgvector)", "redis"], "email": "qa.operator@example.invalid", "password": pw, **seed}
fd = os.open(os.path.join(state_dir, "chatwoot.json"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump(state, f)
print(json.dumps({"account_created": True, "inbox_created": True, "webhook_created": True, "version": version}))
