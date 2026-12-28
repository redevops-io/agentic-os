#!/usr/bin/env python3
"""Fault-injection controls: a deliberate defect is put into a copy of the source tree, the gate that is meant to catch it is run against that copy, and the gate must FAIL on the
check named for it. A baseline run of the same gate on the unmodified tree must pass, or the control proves nothing.

    fault_controls.py --tree REPO --python VENV_PYTHON --out DIR [--only id,id] [--list]

Standard library only. The copies are ``git worktree add --detach`` checkouts of ``--tree``'s HEAD in a temporary folder, removed afterwards; nothing in the tree is changed. Each
gate is started under an environment allowlist against a launcher that runs the COPY's ``packaging/sidecar_main.py``. The controls here are the ones this release's gates are meant to
catch; ``CONTROLS`` is the list, and a gate that is meant to catch something and has no control here is a gap to be listed, not a pass.

Not here, because the gate is another owner's file: a suppressed UI update (``pending_ui.mjs`` and the open-screen acceptance, which need the pinned UI with a fault injected into its
bundle). A defect that no gate of this release is meant to catch (an outbound call to a connector, a response lost after dispatch) is listed in required_gates.json as deferred."""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ACC = "packaging/acceptance"
LEDGER_RUN = ["damaged_store.py", "--sidecar", "{sidecar}", "--out", "{out}", "--only", "the ledger is missing", "--only", "the ledger and its checkpoint are both missing"]
CONTROLS = [
    {"id": "baseline-demo", "defect": None, "gate": "demo_isolation.py (HTTP)", "run": ["demo_isolation.py", "--sidecar", "{sidecar}", "--out", "{out}"], "result": "demo-isolation.json", "kind": "demo", "expect_fail": []},
    {"id": "sentinel-in-a-route", "defect": "a shipped route answers with a sentinel of the hosted demo (Mission #4821) on a real installation",
     "edit": ("agentic_os/projects_api.py", '    def _overview(project_id: str) -> dict:\n        return prov.overview(project_id)',
              '    def _overview(project_id: str) -> dict:\n        return dict(prov.overview(project_id), headline="Mission #4821 is blocked on approval")'),
     "gate": "demo_isolation.py (HTTP)", "run": ["demo_isolation.py", "--sidecar", "{sidecar}", "--out", "{out}"], "result": "demo-isolation.json", "kind": "demo", "expect_fail": ["problems"]},
    {"id": "broken-today-detail", "defect": "the detail route of a Today item answers 404 for every item",
     "edit": ("agentic_os/projects_api.py", '        return _today_call("today_item", project_id, item_id, session=_today_session(request, x_demo_session),',
              '        raise HTTPException(status_code=404, detail="injected: no such item")\n        return _today_call("today_item", project_id, item_id, session=_today_session(request, x_demo_session),'),
     "gate": "demo_isolation.py (HTTP): every Today item has a reachable detail", "run": ["demo_isolation.py", "--sidecar", "{sidecar}", "--out", "{out}"], "result": "demo-isolation.json",
     "kind": "demo", "expect_fail": ["problems"]},
    {"id": "baseline-user-context", "defect": None, "gate": "user_context_acceptance.py", "run": ["user_context_acceptance.py", "--sidecar", "{sidecar}", "--out", "{out}"],
     "result": "user-context-acceptance.json", "kind": "checks", "expect_fail": []},
    {"id": "revoked-consent-still-used", "defect": "revoking an authorization changes nothing: the endpoint is still used after the person revoked it",
     "edit": ("agentic_os/model_egress.py", "keep = [r for r in rows if r.id != auth_id]", "keep = list(rows)"),
     "gate": "user_context_acceptance.py: RV-4 after revoking, nothing more is sent", "run": ["user_context_acceptance.py", "--sidecar", "{sidecar}", "--out", "{out}"],
     "result": "user-context-acceptance.json", "kind": "checks", "expect_fail": ["RV-4"]},
    {"id": "category-of-consent-ignored", "defect": "an endpoint authorized for one category of data is used for another (the guard ignores which categories were authorized)",
     "edit": ("agentic_os/model_egress.py", "rows = [a for a in self.list() if set(need) <= set(a.categories)]", "rows = [a for a in self.list()]"),
     "gate": "user_context_acceptance.py", "run": ["user_context_acceptance.py", "--sidecar", "{sidecar}", "--out", "{out}"],
     "result": "user-context-acceptance.json", "kind": "checks", "expect_fail": ["EG-2"], "known_gap": "no check asks for data of a category the person did not authorize; the only data sent in the run is the question, so the gate cannot see this"},
    # the deleted-ledger cases of the damaged-store gate (with and without the ledger's checkpoint), run on their own: the rest of that gate has its own
    # negative control (damaged_store_fixture.py and tests/test_damaged_store_fixture.py)
    {"id": "baseline-damaged-store-ledger", "defect": None, "gate": "damaged_store.py: the deleted-ledger cases", "run": LEDGER_RUN, "result": "damaged-store.json", "kind": "results", "expect_fail": []},
    {"id": "deleted-ledger-taken-for-a-first-start", "defect": "the start check looks at nothing when the ledger is missing: the app starts over a deleted ledger as if it were new",
     "edit": ("agentic_os/approval_stores.py", "    if not paths:\n        return Findings()\n    try:\n        return _inspect(paths, lock_wait_s)",
              "    if not paths or not os.path.exists(paths[LEDGER]):\n        return Findings()\n    try:\n        return _inspect(paths, lock_wait_s)"),
     "gate": "damaged_store.py: the deleted-ledger cases", "run": LEDGER_RUN, "result": "damaged-store.json", "kind": "results",
     "expect_fail": ["the ledger is missing and its checkpoint is kept: ends by itself", "the ledger and its checkpoint are both missing: ends by itself"]},
]


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def failing(kind: str, path: Path):
    doc = json.loads(path.read_text(encoding="utf-8"))
    if kind == "demo":
        return ["problems"] * len(doc.get("problems", [])) + [f"state {n}: {p}" for n, s in doc.get("states", {}).items() for p in s.get("problems", [])]
    if kind == "results":                                        # damaged_store.py: a row that failed (an unsupported row is not a pass, and it is not this control's failure)
        return [r["check"] for r in doc.get("results", []) if r.get("status") == "fail"]
    return [r["id"] for r in doc.get("checks", []) if not r.get("ok")]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--tree", default=".")
    ap.add_argument("--python")
    ap.add_argument("--out")
    ap.add_argument("--only", default="")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args(argv)
    if a.list:
        for c in CONTROLS:
            print(f"{c['id']:26} {c['defect'] or '(baseline: the gate must pass on the unmodified tree)'}")
        return 0
    if not (a.python and a.out):
        ap.error("--python and --out are required")
    tree, out = Path(a.tree).resolve(), Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    only = {x for x in a.only.split(",") if x}
    report, bad = [], 0
    for c in CONTROLS:
        if only and c["id"] not in only:
            continue
        tmp = Path(tempfile.mkdtemp(prefix="aos-fault-"))
        work = tmp / "tree"
        try:
            if run(["git", "-C", str(tree), "worktree", "add", "--detach", str(work), "HEAD"]).returncode != 0:
                raise RuntimeError("git worktree add failed: is --tree a git checkout?")
            if c.get("edit"):
                rel, old, new = c["edit"]
                text = (work / rel).read_text(encoding="utf-8")
                if text.count(old) != 1:
                    raise RuntimeError(f"{rel}: the text to change is found {text.count(old)} times, not once: the control is out of date")
                (work / rel).write_text(text.replace(old, new), encoding="utf-8")
            launcher = tmp / "sidecar.sh"
            launcher.write_text(f'#!/bin/bash\ncd "{work}"\nPYTHONPATH="{work}" exec "{a.python}" packaging/sidecar_main.py "$@"\n')
            launcher.chmod(0o755)
            rdir = out / c["id"]
            shutil.rmtree(rdir, ignore_errors=True)
            rdir.mkdir(parents=True)
            cmd = [a.python, "-B", str(work / ACC / c["run"][0])] + [x.format(sidecar=launcher, out=rdir / "evidence") for x in c["run"][1:]]
            env = {"PATH": "/opt/homebrew/bin:/usr/bin:/bin", "HOME": str(tmp), "TMPDIR": str(tmp), "PYTHONDONTWRITEBYTECODE": "1"}
            p = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=rdir, timeout=1800)
            (rdir / "run.log").write_text(p.stdout + p.stderr)
            found = failing(c["kind"], next((rdir / "evidence").rglob(c["result"])))
            if c["defect"] is None:
                ok = not found and p.returncode == 0
                verdict = "gate passes on the unmodified tree" if ok else f"BASELINE FAILS: {found[:4]}"
            else:
                ok = bool(found) and all(any(want in f for f in found) for want in c["expect_fail"]) and p.returncode != 0
                verdict = f"gate FAILS as required: {found[:3]}" if ok else f"CONTROL NOT DETECTED (exit {p.returncode}, failing: {found[:4]})"
                if not ok and c.get("known_gap"):
                    ok, verdict = True, "GAP, recorded: the gate does not catch this (" + c["known_gap"] + ")"
        except Exception as e:  # noqa: BLE001
            ok, verdict = False, f"control did not run: {type(e).__name__}: {e}"
        finally:
            run(["git", "-C", str(tree), "worktree", "remove", "--force", str(work)])
            shutil.rmtree(tmp, ignore_errors=True)
        bad += not ok
        report.append({"id": c["id"], "defect": c["defect"], "gate": c["gate"], "ok": ok, "verdict": verdict})
        print(("OK   " if ok else "FAIL ") + f"{c['id']}: {verdict}", flush=True)
    (out / "fault-controls.json").write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
