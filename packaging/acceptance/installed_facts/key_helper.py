"""The replay key of a model request, computed by P5's own cache-key function (never a second definition of it).

    python -I key_helper.py         one JSON request per line on stdin; one line per request on stdout: {"key": ...} or {"error": ...}

Only the pinned function below is ever imported: the replay's index.json must name exactly it, and nothing else is loaded. The process
stays up for the whole run (facts_ui.mjs starts it once).
"""
import importlib
import json
import sys

# P5's cache-key function (document hash, model id/fingerprint, prompt version and request). Pinned here, and in facts_ui.mjs.
KEY_FUNCTION = ("context_runtime.contracts.relations", "request_key")


def main() -> int:
    if sys.argv[1:] == ["--name"]:
        print(":".join(KEY_FUNCTION))
        return 0
    key = getattr(importlib.import_module(KEY_FUNCTION[0]), KEY_FUNCTION[1])
    print(json.dumps({"ready": ":".join(KEY_FUNCTION)}), flush=True)
    for line in sys.stdin:
        try:
            print(json.dumps({"key": str(key(json.loads(line)))}), flush=True)
        except Exception as e:  # noqa: BLE001 - the caller refuses the request and records why
            print(json.dumps({"error": f"{type(e).__name__}: {e}"[:300]}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
