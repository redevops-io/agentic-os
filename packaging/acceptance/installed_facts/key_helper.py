"""The replay key of a model request, computed by P5's own cache-key function (never a second definition of it).

    python -I key_helper.py --name                 prints the pinned function
    python -I key_helper.py <replay index.json>    one JSON request per line on stdin ({"model", "messages", "response_format",
                                                   "max_tokens"}); one line per request on stdout: {"key": ...} or {"error": ...}

Only the pinned function below is ever imported (context-runtime's ``relations.request_key``; the replay's index.json must name exactly it).
The function keys an answer by the document, the model (root, artifact digest, served revision), the inference configuration, max_tokens,
the prompt version, the verifier version and the exact request. A request does not carry the document's hash, so the helper computes the
key for each document the replay was recorded from (``records[*].document_sha``) and answers the one key the replay holds; none, or more
than one, is an error. The model's identity comes from the index (``model_root``, ``artifact_digest``, ``model_revision``).
The process stays up for the whole run (facts_ui.mjs starts it once).
"""
import importlib
import json
import sys

# P5's cache-key function. Pinned here, and in facts_ui.mjs.
KEY_FUNCTION = ("context_runtime.contracts.relations", "request_key")


def main() -> int:
    if sys.argv[1:] == ["--name"]:
        print(":".join(KEY_FUNCTION))
        return 0
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    idx = json.load(open(sys.argv[1], encoding="utf-8"))
    if idx.get("key_function") != ":".join(KEY_FUNCTION):
        raise SystemExit("the replay is not keyed by the pinned function")
    key = getattr(importlib.import_module(KEY_FUNCTION[0]), KEY_FUNCTION[1])
    model = {k: idx[k] for k in ("model_root", "artifact_digest", "model_revision")}
    docs = sorted({r["document_sha"] for r in idx["records"].values()})
    held = set(idx["records"])
    print(json.dumps({"ready": ":".join(KEY_FUNCTION), "documents": len(docs)}), flush=True)
    for line in sys.stdin:
        try:
            req = json.loads(line)
            keys = {key(document_sha=d, max_tokens=req.get("max_tokens"), messages=req.get("messages"),
                        response_format=req.get("response_format"), **model) for d in docs}
            hits = sorted(keys & held)
            out = {"key": hits[0]} if len(hits) == 1 else {"error": f"{len(hits)} recorded answers match this request"}
        except Exception as e:  # noqa: BLE001 - the caller refuses the request and records why
            out = {"error": f"{type(e).__name__}: {e}"[:300]}
        print(json.dumps(out), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
