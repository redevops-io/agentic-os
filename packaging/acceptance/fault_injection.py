#!/usr/bin/env python3
"""Do the gates FAIL when the thing they guard is broken? Each control puts one real defect in front of a gate and requires that the gate says so.

    python packaging/acceptance/fault_injection.py --out DIR [--control FI-3] [--long] [--ui-dir DIR]
    needs: the Python with what the app ships installed (".[projects,duckdb,documents]"), node and Playwright with Chromium in $PW_ROOT, and a built UI (agentic_os/projects_ui, or --ui-dir).

A control PASSES when its gate FAILED in the way it is meant to (the expected check or problem is among what it reported). A gate that stays green under its control is the finding.
The result is DIR/fault-injection.json: [{id, gate, defect, expected, observed, detected}]. Faults are made only in a throwaway copy of the UI, or in the connector data of one
sidecar process (fault_injection_main.py); nothing of the product changes.

  FI-1   a sample (demo) sentinel in what a shipped connector says                     -> demo-isolation-http   (a sentinel in /api/projects/main/apps; the card is not the shipped one)
  FI-2   the same, extra card for an app that does not exist                           -> demo-isolation-http
  FI-3   the same, seen in a browser on the Connections screens                        -> demo-isolation-ui     (a sentinel or a non-exempt card on a screen)
  FI-9   a demo sentinel in the OUTPUT OF A SHIPPED ADAPTER (the files connector's row)  -> demo-isolation-http   (a sentinel in /api/projects/main/sources, state "partial")
  FI-10  the same, seen in a browser                                                   -> demo-isolation-ui     (a sentinel on a Data sources screen)
  FI-4   the shared store of what waits stops refreshing (no timers)                   -> approval-records      (the list never says it is out of date) and, with --long, open-screens
  FI-5   a browser state that was asked for cannot run (no Playwright; no browser)      -> demo-isolation-ui     (exit status not 0: "not run" is a problem)
  FI-6   a navigation button that cannot be pressed                                    -> demo-isolation-ui     ("not reached", never a skipped screen)
  FI-7   the Dashboards button of the top bar cannot be pressed                        -> pending-ui            (a press that fails fails the run; it was swallowed before)
  FI-8   the hosted-demo control run against an installation that shows no demo        -> demo-isolation-ui     (the negative control must find the demo's own content)
  FI-11  the running service does not notice that its ledger (events.jsonl) was deleted  -> approval-records      (R8 and R9 fail; R1, a cut ledger, still passes)
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
INJECT = os.path.join(HERE, "fault_injection_main.py")


def _load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


di = _load("demo_isolation")
CLEAN = [sys.executable, os.path.join(REPO, "packaging", "sidecar_main.py")]


def faulty(fault):
    return [sys.executable, INJECT, "--fault=" + fault]


def ui_dir_of(args):
    if args.ui_dir:
        return os.path.abspath(args.ui_dir)
    from agentic_os import projects_api
    return str(projects_api._ui_dir()) if hasattr(projects_api, "_ui_dir") else os.path.join(REPO, "agentic_os", "projects_ui")


def faulty_ui(base, kind, root):
    """A throwaway copy of the built UI with one defect injected through index.html (the bundle itself is untouched)."""
    d = os.path.join(root, "ui-" + kind)
    shutil.copytree(base, d)
    index = os.path.join(d, "index.html")
    html = open(index, encoding="utf-8").read()
    # the app's Content-Security-Policy allows scripts and styles of its own origin only: the defect is a FILE served next to the bundle, not an inline element
    files = {
        # no periodic read of anything: the shared store of what waits reads once and never again (the visible-window poll, the badge poll, every timer)
        "no-timers": ("fault.js", "window.setInterval = function () { return 0; };\n"),
        # the Connections button of the rail cannot be pressed
        "nav-dead": ("fault.css", "nav[aria-label=Primary] button[aria-label^=Connections]{pointer-events:none}\n"),
        # the Dashboards button of the top bar cannot be pressed
        "dashboards-dead": ("fault.css", "button.topdash{pointer-events:none}\n"),
    }
    name, body = files[kind]
    assert "<head>" in html
    open(os.path.join(d, "assets", name), "w", encoding="utf-8").write(body)
    tag = '<script src="/assets/fault.js"></script>' if name.endswith(".js") else '<link rel="stylesheet" href="/assets/fault.css">'
    open(index, "w", encoding="utf-8").write(html.replace("<head>", "<head>" + tag, 1))
    return d


def node_env(extra=None):
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "PW_ROOT", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "PLAYWRIGHT_BROWSERS_PATH")}
    env["PYTHONPATH"] = REPO
    env.update(extra or {})
    return env


def run_node(script, args, extra_env, timeout=1500):
    r = subprocess.run(["node", os.path.join(HERE, script)] + args, capture_output=True, text=True, timeout=timeout, env=node_env(extra_env))
    return r.returncode, r.stdout + r.stderr


def result(cid, gate, defect, expected, observed, detected, extra=None):
    row = {"id": cid, "gate": gate, "defect": defect, "expected": expected, "observed": observed, "detected": bool(detected)}
    row.update(extra or {})
    print("%-5s %-9s %s" % (cid, "DETECTED" if detected else "NOT DETECTED", defect))
    return row


class World:
    def __init__(self, root):
        self.root = root
        self._sent = None

    def sentinels(self):
        if self._sent is None:
            self._sent = di.derive_sentinels(CLEAN, tempfile.mkdtemp(prefix="derive-", dir=self.root), REPO)
        return self._sent


def http_control(world, cid, fault, defect, must_say, state="empty"):
    sent, foreign, _ = world.sentinels()
    clean = di.build_state(state, world.root, CLEAN, REPO)
    try:
        _, clean_problems = di.run_sweep(clean, sent, foreign)
    finally:
        clean.stop()
    ins = di.build_state(state, tempfile.mkdtemp(prefix="fi-", dir=world.root), faulty(fault), REPO)
    try:
        _, problems = di.run_sweep(ins, sent, foreign)
    finally:
        ins.stop()
    seen = [p for p in problems if re.search(must_say, p)]
    return result(cid, "demo-isolation-http", defect, must_say, {"clean_problems": len(clean_problems), "problems": len(problems), "matching": seen[:3]},
                  not clean_problems and bool(seen))


def ui_sweep_on(world, ui, label, command=None, expect_sample=False, state_env=None):
    sent, _, _ = world.sentinels()
    ins = di.Install("fi-" + label, tempfile.mkdtemp(prefix="fi-", dir=world.root), command or CLEAN, REPO, dict(state_env or {}, PROJECTS_UI_DIR=ui) if ui else state_env).start()
    try:
        return di.ui_sweep(ins.target, sent, label, os.path.join(world.root, "out-" + label), expect_sample=expect_sample)
    finally:
        ins.stop()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--control", default="all")
    ap.add_argument("--long", action="store_true", help="also run open_screens_ui.mjs under the stopped store (about 20 minutes)")
    ap.add_argument("--ui-dir", help="the built UI to damage (default: the one the app serves)")
    args = ap.parse_args(argv)
    os.makedirs(args.out, exist_ok=True)
    root = tempfile.mkdtemp(prefix="fault-injection-")
    world = World(root)
    base_ui = ui_dir_of(args)
    rows = []
    want = lambda cid: args.control in ("all", cid)
    try:
        if want("FI-1"):
            rows.append(http_control(world, "FI-1", "connector-text", "a demo customer's refund in the description of a shipped connector", r"sentinel .*(sarah chen|4821)|not exactly a shipped connector guide"))
        if want("FI-2"):
            rows.append(http_control(world, "FI-2", "connector-extra-card", "a card for an app that does not exist, named like a demo customer", r"not exactly a shipped connector guide|sentinel"))
        if want("FI-3"):
            res = ui_sweep_on(world, None, "fi3", command=faulty("connector-text"))
            hits = [p for p in (res.get("problems") or []) if re.search(r"sentinel|string:|name:", p)]
            rows.append(result("FI-3", "demo-isolation-ui", "the same defect, on the Connections screens", "a sentinel on a Connections screen", {"problems": len(res.get("problems") or []), "matching": hits[:3]}, bool(hits)))
        if want("FI-9"):
            rows.append(http_control(world, "FI-9", "adapter-source", "a demo sentinel in the output of a shipped adapter (the files connector's row for a registered folder), not in a route",
                                     r"sources.*sentinel|sentinel .*(customer policy docs|4821)", state="partial"))
        if want("FI-10"):
            sent, _, _ = world.sentinels()
            ins = di.build_state("partial", tempfile.mkdtemp(prefix="fi-", dir=world.root), faulty("adapter-source"), REPO)
            try:
                res = di.ui_sweep(ins.target, sent, "fi10", os.path.join(world.root, "out-fi10"))
            finally:
                ins.stop()
            hits = [p for p in (res.get("problems") or []) if re.search(r"Data sources|Today|Summary|Sources", p) and re.search(r"sentinel|string:|name:", p)]
            rows.append(result("FI-10", "demo-isolation-ui", "the same defect, in the browser", "a sentinel on a Data sources screen", {"problems": len(res.get("problems") or []), "matching": hits[:3]}, bool(hits)))
        if want("FI-4"):
            ui = faulty_ui(base_ui, "no-timers", root)
            out = os.path.join(args.out, "fi4-records")
            code, text = run_node("approval_records_ui.mjs", [" ".join(CLEAN), os.path.join(out, "result.json"), out], {"AA_UI_DIR": ui})
            m = re.search(r"(\d+) passed, (\d+) failed", text)
            failed_names = [l for l in text.splitlines() if l.startswith("FAIL")]
            rows.append(result("FI-4", "approval-records", "no timer runs: the shared store of what waits never reads again", "R1, R3 and R7 fail", {"exit": code, "summary": m.group(0) if m else text[-200:], "failed": [f[:60] for f in failed_names]},
                               code != 0 and any(f.startswith("FAIL  R1") for f in failed_names) and any(f.startswith("FAIL  R7") for f in failed_names)))
            if args.long:
                out2 = os.path.join(args.out, "fi4-open-screens")
                code, text = run_node("open_screens_ui.mjs", [" ".join(CLEAN), os.path.join(out2, "result.json"), out2], {"AA_UI_DIR": ui}, timeout=3600)
                m = re.search(r"(\d+) passed, (\d+) failed", text)
                rows.append(result("FI-4b", "open-screens", "the same, in the open-screen run", "a large part of the run fails", {"exit": code, "summary": m.group(0) if m else text[-200:]}, code != 0 and bool(m) and int(m.group(2)) > 100))
        if want("FI-11"):
            out = os.path.join(args.out, "fi11-records")
            code, text = run_node("approval_records_ui.mjs", [" ".join(faulty("ledger-unwatched")), os.path.join(out, "result.json"), out], {"AA_UI_DIR": base_ui})
            m = re.search(r"(\d+) passed, (\d+) failed", text)
            failed_names = [l for l in text.splitlines() if l.startswith("FAIL")]
            rows.append(result("FI-11", "approval-records", "the running service does not notice that its ledger was deleted", "R8 and R9 fail, R1 (a cut ledger) still passes",
                               {"exit": code, "summary": m.group(0) if m else text[-200:], "failed": [f[:60] for f in failed_names]},
                               code != 0 and any(f.startswith("FAIL  R8") for f in failed_names) and any(f.startswith("FAIL  R9") for f in failed_names)
                               and not any(f.startswith("FAIL  R1 ") for f in failed_names)))
        if want("FI-5"):
            empty = tempfile.mkdtemp(prefix="no-pw-", dir=root)
            env = dict(os.environ, PW_ROOT=empty)
            r1 = subprocess.run([sys.executable, os.path.join(HERE, "demo_isolation.py"), "--command", " ".join(CLEAN), "--ui", "--out", os.path.join(args.out, "fi5a")], capture_output=True, text=True, env=env, timeout=900)
            env2 = dict(os.environ, PLAYWRIGHT_BROWSERS_PATH=tempfile.mkdtemp(prefix="no-browser-", dir=root))
            r2 = subprocess.run([sys.executable, os.path.join(HERE, "demo_isolation.py"), "--command", " ".join(CLEAN), "--ui", "--out", os.path.join(args.out, "fi5b")], capture_output=True, text=True, env=env2, timeout=1500)
            rows.append(result("FI-5", "demo-isolation-ui", "no Playwright installed (a), and no browser for it (b)", "exit status not 0 in both; (b) says 'not run'",
                               {"exit_no_playwright": r1.returncode, "exit_no_browser": r2.returncode, "says_not_run": "not run" in (r2.stdout + r2.stderr)}, r1.returncode != 0 and r2.returncode != 0 and "not run" in (r2.stdout + r2.stderr)))
        if want("FI-6"):
            ui = faulty_ui(base_ui, "nav-dead", root)
            res = ui_sweep_on(world, ui, "fi6")
            hits = [p for p in (res.get("problems") or []) if re.search(r"Connections.*not reached", p)]
            rows.append(result("FI-6", "demo-isolation-ui", "the Connections button of the rail cannot be pressed", "'Connections: not reached' (a problem, not a skipped screen)", {"problems": len(res.get("problems") or []), "matching": hits[:2], "screens": res.get("screens")}, bool(hits)))
        if want("FI-7"):
            ui = faulty_ui(base_ui, "dashboards-dead", root)
            out = os.path.join(args.out, "fi7-pending")
            code, text = run_node("pending_ui.mjs", [" ".join(CLEAN), os.path.join(out, "result.json"), out], {"AA_UI_DIR": ui})
            rows.append(result("FI-7", "pending-ui", "the Dashboards button cannot be pressed", "the run fails (before: the press was swallowed and the run passed)", {"exit": code, "tail": text.strip().splitlines()[-1] if text.strip() else ""}, code != 0))
        if want("FI-8"):
            res = ui_sweep_on(world, None, "fi8", expect_sample=True)
            hits = [p for p in (res.get("problems") or []) if "negative control" in p]
            rows.append(result("FI-8", "demo-isolation-ui", "the hosted-demo control run on an installation that shows no demo", "'negative control: ...' problems", {"problems": len(res.get("problems") or []), "matching": hits[:3]}, bool(hits)))
    finally:
        shutil.rmtree(root, ignore_errors=True)
    with open(os.path.join(args.out, "fault-injection.json"), "w", encoding="utf-8") as fh:
        json.dump({"controls": rows, "detected": sum(1 for r in rows if r["detected"]), "total": len(rows)}, fh, indent=1)
    print("%d of %d controls detected" % (sum(1 for r in rows if r["detected"]), len(rows)))
    return 0 if rows and all(r["detected"] for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
