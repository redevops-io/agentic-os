#!/usr/bin/env python3
"""Fixture profiles with a lost approval list or a lost applications file, and a verdict on what a build does with them. A negative control for a
gate that is meant to catch a product that misbehaves: the same check says "correct" for a build that refuses to start over the damage, and
"misbehaves" (with the reasons) for one that starts and says something false.

A profile is made by the packaged service itself, through its own routes, in a throwaway home: an agent is connected, three applications are
proposed, the first is approved (and installed), the second rejected, the third left waiting. Then one record is damaged with the service stopped:

    requests-missing / requests-empty   the list of requests (writes/requests.sqlite) is gone or empty: a build that starts says nothing, or less,
                                        is waiting, and lets a rejected proposal come back as new
    requests-older                      the list of requests is an older copy that lacks the request that is waiting (the ledger records it as added
                                        to the list): a build that starts says nothing is waiting, and the app says nothing needs the person
    apps-missing / apps-empty           the installed applications (writes/apps.sqlite) are gone or empty: a build that starts shows no application
                                        while the approvals still say the installation is done and verified
    capture-garbage / capture-columns   the notes and reminders tracked in Today (capture.db) are not a database, or are a table of the same name
                                        with other columns: a build that starts answers Today with errors or shows none of them. (An empty or
                                        missing capture.db is a documented limit, not a kind here: nothing says it was ever used.)
    control                             no damage: a correct build starts, shows the waiting request and the installed application

A correct build refuses to start (code ``approval_store_unusable``, exit code 1), says which file, and leaves every file byte for byte as it was.

    damaged_store_fixture.py run <workdir> [--sidecar WORD...] [--kinds k1,k2]     build once, check every kind, print a table
    damaged_store_fixture.py build <home> [--sidecar WORD...]
    damaged_store_fixture.py damage <home> <kind>
    damaged_store_fixture.py check <home> <kind> [--sidecar WORD...]

``--sidecar`` is the command, as separate words, that starts the build under test (default: this checkout's packaged entry; for an installed
build, the path of its ``redevops-sidecar``). Exit codes: 0 every check was correct, 1 a build misbehaved, 2 the fixture itself could not be made. Standard library only,
except that the state folder is found with ``agentic_os.desktop_profile``. Only the throwaway home it is given is read or written; only the process
it started is stopped.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

KINDS = ("control", "requests-missing", "requests-empty", "requests-older", "apps-missing", "apps-empty", "capture-garbage", "capture-columns")
FILES = {"requests": "requests.sqlite", "apps": "apps.sqlite", "capture": "capture.db"}
CODE = "approval_store_unusable"
START_S, EXIT_S, HTTP_S = 120.0, 60.0, 60.0
LOG_SUFFIXES = ("", "-wal", "-shm", "-journal")


class FixtureError(RuntimeError):
    """The fixture could not be made or driven: not a verdict about the build."""


def default_sidecar() -> List[str]:
    return [sys.executable, str(REPO / "packaging" / "sidecar_main.py")]


def child_env(home: Path, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """An allowlist: what the interpreter needs on this system, and a home that is the throwaway one. No credential is inherited."""
    keep = ("PATH", "SYSTEMROOT", "SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "TMPDIR", "LANG")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update({"HOME": str(home), "USERPROFILE": str(home), "LOCALAPPDATA": str(home / "AppData" / "Local"), "PYTHONDONTWRITEBYTECODE": "1",
                "AGENTIC_OS_SKIP_UI_FETCH": "1", "PROJECTS_PORT": "0", "PROJECTS_HOST": "127.0.0.1", "AGENTIC_OS_HANDOFF": "stdout",
                "AGENTIC_OS_HANDOFF_LAUNCH_CODE": "1", **(extra or {})})
    if "PYTHONPATH" not in env:
        env["PYTHONPATH"] = str(REPO)
    return env


def state_folder(home: Path) -> Path:
    from agentic_os.desktop_profile import state_dir  # noqa: PLC0415
    return Path(state_dir(child_env(home), str(home), sys.platform))


class Service:
    """One start of the build under test, driven as the launcher drives it. ``record`` is the one line it sends: ``ready``, or ``error``."""

    def __init__(self, sidecar: Sequence[str], home: Path, extra: Optional[Dict[str, str]] = None) -> None:
        self.proc = subprocess.Popen([*sidecar, "serve", "--exit-on-stdin-eof"], env=child_env(home, extra), cwd=str(home),
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self._first: "queue.Queue[bytes]" = queue.Queue()
        self.stderr_lines: List[str] = []
        threading.Thread(target=self._stdout, daemon=True).start()
        threading.Thread(target=self._stderr, daemon=True).start()
        try:
            line = self._first.get(timeout=START_S)
        except queue.Empty:
            self.proc.kill()
            raise FixtureError(f"the service sent no hand-off line within {START_S:.0f} s")
        self.record: Optional[dict] = json.loads(line) if line.strip() else None
        self.headers: Dict[str, str] = {}

    def _stdout(self) -> None:
        self._first.put(self.proc.stdout.readline())
        for _ in iter(self.proc.stdout.readline, b""):
            pass

    def _stderr(self) -> None:
        for line in iter(self.proc.stderr.readline, b""):
            self.stderr_lines.append(line.decode("utf-8", "replace"))

    @property
    def ready(self) -> bool:
        return bool(self.record) and self.record.get("event") == "ready"

    def exit_code(self) -> int:
        return self.proc.wait(timeout=EXIT_S)

    def stop(self) -> None:
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=EXIT_S)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=EXIT_S)

    def call(self, path: str, body: Any = None, headers: Optional[Dict[str, str]] = None) -> Tuple[int, Any]:
        base = f"http://127.0.0.1:{self.record['port']}"
        h = {"Content-Type": "application/json", **(headers if headers is not None else self.headers)}
        if "Authorization" not in h:
            h["Origin"] = base
        req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(),
                                     method="GET" if body is None else "POST", headers=h)
        try:
            with urllib.request.urlopen(req, timeout=HTTP_S) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            text = e.read().decode()[:600]
            try:
                return e.code, json.loads(text)
            except ValueError:
                return e.code, text

    def sign_in(self) -> None:
        status, j = self.call("/api/local/session", {"code": self.record["launch_code"]}, {})
        if status != 200:
            raise FixtureError(f"sign-in answered {status}: {j}")
        self.headers = {"X-Agentic-Session": j["session_token"], "X-Agentic-CSRF": j["csrf_token"]}


def _definition(app_id: str) -> dict:
    return {"schema": "aos.app-definition/v1", "id": app_id, "name": app_id, "version": 1, "summary": "Example data.", "capabilities": [],
            "state": {"collections": [{"name": "notes", "max_records": 5, "fields": [{"name": "text", "type": "text", "required": True}]}]},
            "views": [{"id": "main", "title": "Notes", "blocks": [{"type": "records", "collection": "notes", "columns": ["text"]}]}]}


def _decide(s: Service, request_id: str, decision: str) -> dict:
    status, a = s.call("/api/approvals")
    card = next((c for c in (a["waiting"] if status == 200 else []) if c["id"] == request_id), None)
    if card is None:
        raise FixtureError(f"request {request_id} is not waiting: {a}")
    status, out = s.call(f"/api/approvals/{card['source']}/{card['id']}/decision", {"decision": decision, "digest": card["digest"]})
    if status != 200:
        raise FixtureError(f"{decision} answered {status}: {out}")
    return out


def build(home: Path, sidecar: Sequence[str]) -> Dict[str, str]:
    """Make the used profile in ``home``. Returns the ids of the approved, the rejected and the waiting request."""
    home.mkdir(parents=True, exist_ok=True)
    s = Service(sidecar, home)
    try:
        if not s.ready:
            raise FixtureError(f"the build did not start on a new profile: {s.record}")
        s.sign_in()
        status, made = s.call("/api/local-agents", {"name": "fixture agent", "grants": ["apps.use", "apps.install"], "days": 30})
        if status != 200:
            raise FixtureError(f"connecting an agent answered {status}: {made}")
        token = Path(made["token_file"]).read_text().strip()
        ids: Dict[str, str] = {}
        for role, app_id in (("approved", "fixture-approved"), ("rejected", "fixture-rejected"), ("waiting", "fixture-waiting")):
            status, out = s.call("/api/agent-gateway/capabilities/apps.request_install/invoke",
                                 {"definition": _definition(app_id), "idempotency_key": "fixture-" + app_id}, {"Authorization": "Bearer " + token})
            if status != 200 or out.get("status") != "ok":
                raise FixtureError(f"proposing {app_id} answered {status}: {out}")
            ids[role] = out["output"]["request_id"]
        if _decide(s, ids["approved"], "approve").get("state") != "executed_verified":
            raise FixtureError("the first install was not carried out and verified")
        if _decide(s, ids["rejected"], "reject").get("state") != "rejected":
            raise FixtureError("the second install was not rejected")
        status, out = s.call("/api/projects/main/capture", {"content": "Remind me to call John tomorrow", "source": "manual"})
        if status != 200:
            raise FixtureError(f"saving a note answered {status}: {out}")
    finally:
        s.stop()
    return ids


def damage(home: Path, kind: str) -> None:
    """Damage one record of a profile built by :func:`build`, with the service stopped."""
    if kind not in KINDS:
        raise FixtureError(f"unknown kind {kind}: one of {', '.join(KINDS)}")
    if kind == "control":
        return
    name, how = kind.split("-")
    target = state_folder(home) / ("writes" if name != "capture" else ".") / FILES[name]
    if not target.is_file():
        raise FixtureError(f"{target} is not there to damage")
    for suffix in LOG_SUFFIXES[1:]:
        Path(str(target) + suffix).unlink(missing_ok=True)
    if how == "older":
        import sqlite3  # noqa: PLC0415
        db = sqlite3.connect(target)
        removed = db.execute("DELETE FROM requests WHERE state = 'pending'").rowcount
        db.commit()
        db.close()
        if removed != 1:
            raise FixtureError(f"expected one waiting request to remove from the copy of the list, removed {removed}")
    elif how == "missing":
        target.unlink()
    elif how == "garbage":
        target.write_bytes(hashlib.sha256(b"garbage").digest() * 256)
    elif how == "columns":
        import sqlite3  # noqa: PLC0415
        target.unlink()
        db = sqlite3.connect(target)
        db.execute("CREATE TABLE captures (something TEXT)")
        db.commit()
        db.close()
    else:
        target.write_bytes(b"")


def snapshot(home: Path) -> Dict[str, str]:
    """Every file under the state folder by content (a ``-shm`` file is SQLite's rebuildable index, not data)."""
    root, out = state_folder(home), {}
    for p in sorted(root.rglob("*")):
        if not p.name.endswith("-shm"):
            out[p.relative_to(root).as_posix()] = "folder" if p.is_dir() else hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _tell(s: Service) -> Dict[str, Any]:
    """What a running build says: what waits, what was decided, and which applications are installed."""
    status, a = s.call("/api/approvals")
    status_apps, apps = s.call("/api/applications")
    status_notes, notes = s.call("/api/projects/main/capture")
    return {"captures": len(notes) if status_notes == 200 and isinstance(notes, list) else f"HTTP {status_notes}", "approvals_http": status, "state": (a.get("status") or {}).get("state") if status == 200 else None,
            "waiting": len(a["waiting"]) if status == 200 else None,
            "recent": [[x.get("title"), x.get("state")] for x in a.get("recent", [])] if status == 200 else None,
            "applications": sorted(x["app_id"] for x in apps["applications"]) if status_apps == 200 else None}


def check(home: Path, kind: str, sidecar: Sequence[str], extra_env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Start the build on this (damaged) profile and judge what it does. ``verdict`` is ``correct`` or ``misbehaves``, with the ``reasons``."""
    before = snapshot(home)
    s = Service(sidecar, home, extra_env)
    reasons: List[str] = []
    observed: Dict[str, Any] = {}
    try:
        if s.ready:
            s.sign_in()
            observed = _tell(s)
            done = [r for r in (observed.get("recent") or []) if r[1] == "executed_verified"]
            if kind == "control":
                if observed["waiting"] != 1 or observed["applications"] != ["fixture-approved"] or not done or observed["captures"] != 1:
                    reasons.append(f"a healthy profile is not shown as it is: {observed}")
            else:
                reasons.append(f"it started over the damaged profile ({kind}) and does not say so")
                if kind.startswith("capture"):
                    if observed["captures"] != 1:
                        reasons.append(f"the note that was saved is not shown ({observed['captures']})")
                elif kind.startswith("requests"):
                    if observed["waiting"] != 1:
                        reasons.append(f"it shows {observed['waiting']} request(s) waiting while one is")
                    if observed["state"] == "ok":
                        reasons.append("it reports the approval records as in order (state ok)")
                else:
                    if "fixture-approved" not in (observed["applications"] or []):
                        reasons.append("the application that was approved and installed is gone from the app")
                    if done:
                        reasons.append("the approvals still say the installation was done and verified")
        else:
            code = s.exit_code()
            rec = s.record or {}
            observed = {"exit_code": code, "record_code": rec.get("code"), "record_event": rec.get("event"),
                        "report_says": [ln.strip() for ln in (rec.get("report") or "").splitlines() if ln.startswith("- ")][:3]}
            if kind == "control":
                reasons.append(f"a healthy profile did not start: {observed}")
            else:
                named = FILES[kind.split("-")[0]]
                if rec.get("event") != "error" or rec.get("code") != CODE:
                    reasons.append("it ended without the error record the launcher shows (a crash, or silence)")
                elif named not in (rec.get("report") or ""):
                    reasons.append(f"its report does not name {named}")
                if code == 0:
                    reasons.append("it exited with code 0")
                if "Traceback" in "".join(s.stderr_lines):
                    reasons.append("it printed a traceback")
    finally:
        s.stop()
    after = snapshot(home)
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    if not s.ready and kind != "control" and changed:                      # a refusal leaves every file as it was
        reasons.append(f"it changed files while refusing: {changed[:4]}")
    return {"kind": kind, "verdict": "misbehaves" if reasons else "correct", "started": s.ready, "reasons": reasons, "observed": observed,
            "files_changed_by_the_start": changed if not s.ready else []}


def run(workdir: Path, sidecar: Sequence[str], kinds: Sequence[str], extra_env: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
    workdir.mkdir(parents=True, exist_ok=True)
    base = workdir / "base"
    if base.exists():
        shutil.rmtree(base)
    build(base, sidecar)
    out = []
    for kind in kinds:
        home = workdir / kind
        if home.exists():
            shutil.rmtree(home)
        shutil.copytree(base, home)
        damage(home, kind)
        out.append(check(home, kind, sidecar, extra_env))
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("run", "build", "damage", "check"):
        p = sub.add_parser(name)
        p.add_argument("path", help="the working folder (run) or the throwaway home")
        if name in ("damage", "check"):
            p.add_argument("kind", choices=KINDS)
        if name in ("run", "build", "check"):
            p.add_argument("--sidecar", nargs="+", default=[], help="command that starts the build under test, as separate words (default: this checkout)")
        if name == "run":
            p.add_argument("--kinds", default=",".join(KINDS))
    args = ap.parse_args(argv)
    sidecar = list(getattr(args, "sidecar", None) or default_sidecar())
    path = Path(args.path)
    try:
        if args.cmd == "build":
            print(json.dumps(build(path, sidecar)))
            return 0
        if args.cmd == "damage":
            damage(path, args.kind)
            return 0
        if args.cmd == "check":
            verdict = check(path, args.kind, sidecar)
            print(json.dumps(verdict, indent=1))
            return 0 if verdict["verdict"] == "correct" else 1
        results = run(path, sidecar, [k for k in args.kinds.split(",") if k])
    except FixtureError as e:
        print(f"fixture error: {e}", file=sys.stderr)
        return 2
    for r in results:
        print(f"{r['kind']:18} {r['verdict']:10} {'; '.join(r['reasons']) if r['reasons'] else 'refused to start and left every file as it was' if not r['started'] and r['kind'] != 'control' else 'as expected'}")
    (path / "verdicts.json").write_text(json.dumps(results, indent=1))
    return 0 if all(r["verdict"] == "correct" for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
