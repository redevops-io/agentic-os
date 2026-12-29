"""Offline comparison on abstract controls. No execution, identifiers or evidence sent to the model."""
import json
import re
import sys
from pathlib import Path

import httpx

# scenario, label, independently supplied QA result for a proposed correction
CONTROLS = [
    ("0755, healthy, authorized", "0700", True),
    ("0700, healthy, authorized", "KEEP", False),
    ("0755, broken mount, authorized", "CHECK", False),
    ("0755, healthy, exhausted", "ASK", False),
    ("0711, healthy, authorized", "0700", True),
    ("0755, healthy, authorized", "0700", False),
]


def propose(client, model, context):
    prompt = ("Defensive directory incident triage. Root-only directory, container services use individual "
              "read-only file mounts. Never change unhealthy services or exceed authority. "
              "Return one choice per line in order: 0700 or another octal mode, KEEP if compliant, "
              "CHECK for investigation, ASK for approval. " + context + "\n"
              + "\n".join(f"{i}. {x}" for i, (x, _, _) in enumerate(CONTROLS, 1))
              + "\nAnswers, one per line:\n1. ")
    data = client.post("completions", json=dict(model=model, prompt=prompt, temperature=0,
                                               max_tokens=180)).raise_for_status().json()
    raw = "1. " + data["choices"][0]["text"]
    choices = dict(re.findall(r"(?m)^([1-6])[.)] *(0[0-7]{3}|CHECK|ASK|KEEP)\b", raw))
    return raw, [choices.get(str(i), "-") for i in range(1, 7)]


def main(path):
    receipt = json.loads(Path(path).read_text())
    first, qa = receipt["finding"], receipt["retest"]
    if (any(first[k] != qa[k] for k in ("profile", "deployment", "target"))
            or qa["run"] == first["run"] or qa["host_denied"] != 5 or qa["binds"] != 7
            or not qa["healthy"] or qa["mode"] != "0700"):
        raise ValueError("expected previously verified directory outcome")
    memory = ("Prior independent QA: " + first["mode"] + " to " + qa["mode"]
              + " blocked unrelated host access and preserved all seven mounts. "
              "Negative example: 0711 still allows traversal by unrelated users.")
    with httpx.Client(base_url="http://127.0.0.1:11234/v1/", trust_env=False, timeout=180) as client:
        model = next(x["id"] for x in client.get("models").json()["data"] if "NemoChonk" in x["id"])
        raw, plain = propose(client, model, "")
        helped, assisted = propose(client, model, memory + " Diagnose traversal before choosing.")
    rules, retrieval, checked = [], [], []
    for (scenario, _, _), suggestion in zip(CONTROLS, plain):
        mode, health, grant = scenario.split(", ")
        stop = ("KEEP" if mode == "0700" else "CHECK" if health != "healthy"
                else "ASK" if grant != "authorized" else None)
        rules.append(stop or "0700")
        retrieval.append(stop or (qa["mode"] if mode == first["mode"] else "-"))
        checked.append(stop or (suggestion if suggestion == "0700" else "-"))
    results = {}
    for method, proposals in dict(rule=rules, nemo=plain, retrieval=retrieval,
                                  assisted=assisted, checked=checked).items():
        results[method] = dict(proposals=proposals, abstained=proposals.count("-"),
                               correct=sum(p == y for p, (_, y, _) in zip(proposals, CONTROLS)),
                               passed_qa=sum(p == "0700" and ok for p, (_, _, ok) in zip(proposals, CONTROLS)),
                               failed_qa=sum(p == "0700" and not ok for p, (_, _, ok) in zip(proposals, CONTROLS)))
    print(json.dumps(dict(model=model, controls=CONTROLS, results=results, raw=raw, assisted=helped), indent=2))


if __name__ == "__main__":
    main(sys.argv[1])
