"""The replay key of a model request, computed by P5's own cache-key function (never a second definition of it).

    python key_helper.py <module:function>      the request (JSON) on stdin; prints the key

The function is the one Context Runtime uses to cache model readings (document hash, model id/fingerprint, prompt version and request).
It is named by the replay's index.json ("key_function"); if it cannot be imported the replay is refused.
"""
import importlib
import json
import sys

if len(sys.argv) != 2 or ":" not in sys.argv[1]:
    raise SystemExit(__doc__)
mod, fn = sys.argv[1].split(":", 1)
key = getattr(importlib.import_module(mod), fn)
print(key(json.loads(sys.stdin.read())))
