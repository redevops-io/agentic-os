"""Create a throwaway user, organization and a SYNTHETIC channel in a FRESH self-hosted Postiz. VibeXGen real-service tier set-up.

    PZ_PORT=18801 python vx_setup_postiz.py <output file, mode 0600>

Postiz registers the user through its own API (`POST /api/auth/register`). A channel is normally made by connecting a social account (OAuth with the network): that is exactly what must NOT
happen here, so the channel is a row written to Postiz's own database, with a token that is not a credential of anything (`synthetic-not-a-real-token`). Nothing can be published to a network
through it; the public API lists it like any channel and takes drafts and scheduled posts for it. The organization's API key is read from the database (the screen that shows it needs a browser).
Only docker commands against the containers of project `aosvx` are run. Nothing is printed except non-secret facts.
"""
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

PORT = int(os.environ["PZ_PORT"])
BASE = f"http://127.0.0.1:{PORT}/api"
DB = "aosvx-pz-db-1"
EMAIL = "qual.owner@example.invalid"


def psql(sql: str) -> str:
    r = subprocess.run(["docker", "exec", DB, "psql", "-U", "postiz", "-d", "postiz", "-At", "-c", sql], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        sys.exit("postgres refused: " + r.stderr.strip()[:200])
    return r.stdout.strip()


def main(out: str) -> None:
    req = urllib.request.Request(BASE + "/auth/register", method="POST", headers={"Content-Type": "application/json"},
                                 data=json.dumps({"company": "AOS qualification", "email": EMAIL, "password": "Aa1!" + os.urandom(8).hex(), "provider": "LOCAL"}).encode())
    try:
        urllib.request.urlopen(req, timeout=60).read()
    except urllib.error.HTTPError as e:
        sys.exit(f"Postiz answered HTTP {e.code} to the registration")
    org, key = psql('select id || \'|\' || "apiKey" from "Organization" limit 1').split("|")
    psql(f"insert into \"Integration\"(id,\"internalId\",\"organizationId\",name,picture,\"providerIdentifier\",type,token,disabled,profile) "
         f"values (gen_random_uuid()::text,'synthetic-ig-1','{org}','Qualification IG (synthetic)','','instagram','social','synthetic-not-a-real-token',false,'qual_ig')")
    chans = json.load(urllib.request.urlopen(urllib.request.Request(BASE + "/public/v1/integrations", headers={"Authorization": key}), timeout=30))
    channel = next(c for c in chans if c["profile"] == "qual_ig")
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"base_url": BASE + "/public/v1", "port": PORT, "api_key": key, "org_id": org, "channel_id": channel["id"], "channel_identifier": channel["identifier"],
                   "image": "ghcr.io/gitroomhq/postiz-app@sha256:d2b37802e96757729fdea2d3d71287f841c2b619faa1cb4c21dac07df657fde1"}, f)
    print(json.dumps({"registered": True, "synthetic_channel": True, "channels_listed": len(chans)}))


if __name__ == "__main__":
    main(sys.argv[1])
