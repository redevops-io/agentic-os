#!/usr/bin/env python3
"""The Secret Service (gnome-keyring, KWallet's Secret Service) as the audited user's session sees it: collections, whether each is locked, and each
item's label, attributes and dates. It NEVER reads a secret value (no GetSecret call; `secret-tool search` would print the secret, so it is not used).

    secret_service.py [--match ATTR=VALUE ...] [--json OUT]

The app's item: attributes application=io.redevops.agentic-apps.r0prime, purpose=credential-store-master-key-v1, label "rAIls Apps credential store key"
(the snap and the Store build name their own application id). Exit 0 when an item matches every --match (or no --match), 1 otherwise.
Needs python3-dbus (on Ubuntu desktop by default) and the session bus of the audited login.
"""
from __future__ import annotations

import argparse
import datetime
import json
import sys

import dbus

BUS_NAME, ROOT = "org.freedesktop.secrets", "/org/freedesktop/secrets"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--match", action="append", default=[], help="ATTR=VALUE an item must carry")
    ap.add_argument("--json")
    a = ap.parse_args(argv)
    want = dict(m.split("=", 1) for m in a.match)
    bus = dbus.SessionBus()

    def props(path):
        return dbus.Interface(bus.get_object(BUS_NAME, path), "org.freedesktop.DBus.Properties")

    def when(p, key):
        return datetime.datetime.fromtimestamp(int(p.Get("org.freedesktop.Secret.Item", key)), datetime.timezone.utc).isoformat()

    report, matched = [], 0
    for c in props(ROOT).Get("org.freedesktop.Secret.Service", "Collections"):
        cp = props(c)
        col = {"path": str(c), "label": str(cp.Get("org.freedesktop.Secret.Collection", "Label")),
               "locked": bool(cp.Get("org.freedesktop.Secret.Collection", "Locked")), "items": []}
        for i in cp.Get("org.freedesktop.Secret.Collection", "Items"):
            ip = props(i)
            attrs = {str(k): str(v) for k, v in ip.Get("org.freedesktop.Secret.Item", "Attributes").items()}
            item = {"path": str(i), "label": str(ip.Get("org.freedesktop.Secret.Item", "Label")), "attributes": attrs,
                    "locked": bool(ip.Get("org.freedesktop.Secret.Item", "Locked")), "created": when(ip, "Created"), "modified": when(ip, "Modified")}
            if want and all(attrs.get(k) == v for k, v in want.items()):
                item["matches"] = True
                matched += 1
            col["items"].append(item)
        report.append(col)
    text = json.dumps({"collections": report, "match": want, "matched": matched}, indent=1)
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    print(text)
    return 0 if (matched or not want) else 1


if __name__ == "__main__":
    sys.exit(main())
