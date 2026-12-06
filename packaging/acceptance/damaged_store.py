#!/usr/bin/env python3
"""A damaged approval record, on an INSTALLED candidate: it is explained, nothing starts, nothing changes, and nothing says "nothing waits".

  damaged_store.py --sidecar PATH --out DIR

Standard library only; nothing of the product is imported. The installed service makes a THROWAWAY profile through its own routes (an agent
connected, one request rejected, one waiting) and is driven the way the launcher drives it (the hand-off line on its output). For each kind
of damage, on a fresh copy of that profile, the service is started twice. Each start must end by itself, within a limit, with:
  * the diagnostic "the saved approval records are damaged or cannot be used", naming the damaged file, and no crash trace;
  * the launcher's error record (code approval_store_unusable) and no ready record: nothing was started;
  * no sentence saying that nothing waits;
  * every file under the profile's state folder byte for byte as it was before the start (nothing repaired, made again or removed; SQLite's
    rebuildable -shm index is not compared).
Controls: the untouched copy starts and shows the same waiting request; for damage that can be undone, so does the same copy afterwards.
The list that is an older copy (it lacks the request that is waiting, which the ledger records as added to it) is made with the standard library's sqlite3
on the copy: that request's row is removed, and put back as it was afterwards. It is the black-box finding B06 (an older requests.sqlite was accepted and the
app said nothing needed the person).
A deleted ledger (``writes/events.jsonl``) is two cases: its checkpoint kept, and its checkpoint deleted too. A build that started over either would make an
empty ledger, and a request that was rejected could then be decided again; each is put back afterwards and the same request must wait again.

Damage that cannot be produced here is recorded UNSUPPORTED with the reason (it is never counted as a pass): permissions as root."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import platform
import queue
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request

START_S, EXIT_S = 150.0, 90.0
WINDOWS = os.name == "nt"
ROOT_USER = hasattr(os, "geteuid") and os.geteuid() == 0
TITLE = "the saved approval records are damaged or cannot be used"
#: when only apps.sqlite or the dashboards file is the problem the product's headline says so in other words (agentic_os/approval_stores.py, TITLE_DATA)
TITLE_DATA = "a saved data file is damaged or cannot be used"
CODE = "approval_store_unusable"
NOTHING_WAITS = ("nothing needs you", "nothing is waiting", "no pending approval", "no approvals are waiting")
RESULTS: list = []
OBSERVED: list = []


def check(name: str, ok: bool, detail: object = "") -> bool:
    RESULTS.append({"check": name, "status": "pass" if ok else "fail", "detail": "" if ok else str(detail)[:700]})
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  [{str(detail)[:300]}]"), flush=True)
    return bool(ok)


def unsupported(name: str, why: str) -> None:
    RESULTS.append({"check": name, "status": "unsupported", "detail": why})
    print(f"UNSUPPORTED {name}  [{why}]", flush=True)


class Start:
    """One start of the installed service in ``home``. ``record``: the first hand-off line (ready or error), None when there was none. ``sidecar``: the
    installed file, or a command as separate words (the tests start a source entry this way)."""

    def __init__(self, sidecar, home: str):
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "LANG") if k in os.environ}
        tmp = os.path.join(os.path.dirname(home), "tmp")
        os.makedirs(tmp, exist_ok=True)
        env.update({"PATH": os.environ.get("PATH", ""), "HOME": home, "USERPROFILE": home, "APPDATA": os.path.join(home, "AppData", "Roaming"),
                    "LOCALAPPDATA": os.path.join(home, "AppData", "Local"), "XDG_STATE_HOME": os.path.join(home, ".local", "state"),
                    "XDG_DATA_HOME": os.path.join(home, ".local", "share"), "XDG_CONFIG_HOME": os.path.join(home, ".config"), "TMPDIR": tmp, "TEMP": tmp, "TMP": tmp,
                    "PROJECTS_PORT": "0", "PROJECTS_HOST": "127.0.0.1", "AGENTIC_OS_HANDOFF": "stdout", "AGENTIC_OS_HANDOFF_LAUNCH_CODE": "1"})
        words = list(sidecar) if isinstance(sidecar, (list, tuple)) else [sidecar]
        self.proc = subprocess.Popen(words + ["serve", "--exit-on-stdin-eof"], env=env, cwd=home, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.out: list = []
        self.err: list = []
        first: "queue.Queue[bytes]" = queue.Queue()

        def read(stream, into, announce):
            for n, line in enumerate(iter(stream.readline, b"")):
                into.append(line.decode("utf-8", "replace"))
                if announce and n == 0:
                    first.put(line)
            if announce:
                first.put(b"")
        self.threads = [threading.Thread(target=read, args=(self.proc.stdout, self.out, True), daemon=True),
                        threading.Thread(target=read, args=(self.proc.stderr, self.err, False), daemon=True)]
        for t in self.threads:
            t.start()
        self.timed_out = False
        try:
            line = first.get(timeout=START_S)
        except queue.Empty:
            line, self.timed_out = b"", True
        try:
            self.record = json.loads(line) if line.strip() else None
        except ValueError:
            self.record = None

    @property
    def ready(self) -> bool:
        return bool(self.record) and self.record.get("event") == "ready"

    def ended(self, limit: float = EXIT_S):
        try:
            code = self.proc.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            return None
        for t in self.threads:
            t.join(timeout=30)
        return code

    def stop(self) -> None:
        with contextlib.suppress(OSError):
            self.proc.stdin.close()
        if self.ended() is None:
            self.proc.kill()                                     # by this handle only
            self.proc.wait(timeout=30)

    def text(self) -> str:
        return "".join(self.out) + "".join(self.err)

    def call(self, path: str, body=None, headers=None):
        base = f"http://127.0.0.1:{self.record['port']}"
        h = dict(headers or {})
        if "Authorization" not in h:
            h["Origin"] = base
        req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(), method="GET" if body is None else "POST",
                                     headers={"Content-Type": "application/json", **h})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")[:600]

    def sign_in(self) -> dict:
        status, j = self.call("/api/local/session", {"code": self.record.get("launch_code", "")})
        if status != 200:
            raise RuntimeError(f"no session: {status} {j}")
        return {"X-Agentic-Session": j["session_token"], "X-Agentic-CSRF": j["csrf_token"]}


def waiting(sidecar: str, home: str):
    """Start, ask what waits, stop -> (ids, state) or (None, why it did not start)."""
    s = Start(sidecar, home)
    try:
        if not s.ready:
            return None, (s.record or {}).get("code") or s.text()[-400:]
        status, a = s.call("/api/approvals", headers=s.sign_in())
        if status != 200:
            return None, f"approvals {status}"
        return [c["id"] for c in a["waiting"]], a["status"]["state"]
    finally:
        s.stop()


def definition(app_id: str) -> dict:
    return {"schema": "aos.app-definition/v1", "id": app_id, "name": app_id, "version": 1, "summary": "Example data.", "capabilities": [],
            "state": {"collections": [{"name": "notes", "max_records": 5, "fields": [{"name": "text", "type": "text", "required": True}]}]},
            "views": [{"id": "main", "title": "Notes", "blocks": [{"type": "records", "collection": "notes", "columns": ["text"]}]}]}


def seed(sidecar: str, home: str) -> str:
    """The profile every case copies: an agent connected, one request rejected, one approved and installed (so that apps.sqlite holds an application), one waiting. Returns the waiting id."""
    s = Start(sidecar, home)
    try:
        if not s.ready:
            raise RuntimeError("the installed service did not start on an empty profile: " + s.text()[-800:])
        person = s.sign_in()
        status, made = s.call("/api/local-agents", {"name": "damage probe", "grants": ["apps.use", "apps.install"], "days": 2}, person)
        if status != 200:
            raise RuntimeError(f"connect: {status} {made}")
        with open(made["token_file"], encoding="utf-8") as fh:
            token = fh.read().strip()
        for app_id in ("first-notes", "second-notes", "third-notes"):
            status, out = s.call("/api/agent-gateway/capabilities/apps.request_install/invoke", {"definition": definition(app_id), "idempotency_key": "seed-" + app_id},
                                 {"Authorization": "Bearer " + token})
            if status != 200 or out.get("status") != "ok":
                raise RuntimeError(f"propose: {status} {out}")
        _, a = s.call("/api/approvals", headers=person)
        card = next((c for c in a["waiting"] if "first-notes" in json.dumps(c)), None)
        if card is None:
            raise RuntimeError(f"the first proposal is not waiting: {a['waiting']}")
        status, out = s.call(f"/api/approvals/{card['source']}/{card['id']}/decision", {"decision": "reject", "digest": card["digest"]}, person)
        if status != 200:
            raise RuntimeError(f"reject: {status} {out}")
        _, a = s.call("/api/approvals", headers=person)
        third = next((c for c in a["waiting"] if "third-notes" in json.dumps(c)), None)
        if third is None:
            raise RuntimeError(f"the third proposal is not waiting: {a['waiting']}")
        status, out = s.call(f"/api/approvals/{third['source']}/{third['id']}/decision", {"decision": "approve", "digest": third["digest"], "attested": True}, person)
        if status != 200:
            raise RuntimeError(f"approve: {status} {out}")
        _, a = s.call("/api/approvals", headers=person)
        if len(a["waiting"]) != 1:
            raise RuntimeError(f"expected one waiting: {a['waiting']}")
        return a["waiting"][0]["id"]
    finally:
        s.stop()


def records_root(home: str) -> str:
    """The folder that holds the installed app's records in this profile: the one above ``writes/requests.sqlite``."""
    found = [d for d, _, files in os.walk(home) if os.path.basename(d) == "writes" and "requests.sqlite" in files]
    if len(found) != 1:
        raise RuntimeError(f"expected one writes/requests.sqlite under the profile, found {len(found)}")
    return os.path.dirname(found[0])


def snapshot(root: str) -> dict:
    out = {}
    for d, folders, files in os.walk(root):
        for f in folders:
            out[os.path.relpath(os.path.join(d, f), root).replace("\\", "/")] = "folder"
        for f in files:
            if f.endswith("-shm"):
                continue
            p = os.path.join(d, f)
            try:
                with open(p, "rb") as fh:
                    out[os.path.relpath(p, root).replace("\\", "/")] = hashlib.sha256(fh.read()).hexdigest()
            except OSError as e:
                out[os.path.relpath(p, root).replace("\\", "/")] = "unreadable:" + type(e).__name__
    return out


# ── the damage ──────────────────────────────────────────────────────────────────────────────────────────────────────
def drop_logs(path: str) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        with contextlib.suppress(FileNotFoundError):
            os.remove(path + suffix)


def garbage(path: str) -> None:
    drop_logs(path)
    with open(path, "wb") as fh:
        fh.write(hashlib.sha256(b"garbage").digest() * 256)


def empty(path: str) -> None:
    drop_logs(path)
    open(path, "wb").close()


def missing(path: str) -> None:
    drop_logs(path)
    os.remove(path)


def a_folder(path: str) -> None:
    drop_logs(path)
    os.remove(path)
    os.mkdir(path)


def cut_ledger(path: str) -> None:
    """The last record, which the checkpoint vouches for, cut in half."""
    with open(path, "rb") as fh:
        data = fh.read()
    last = data.rstrip(b"\n").rfind(b"\n") + 1
    with open(path, "wb") as fh:
        fh.write(data[: last + (len(data) - last) // 2])


@contextlib.contextmanager
def unreadable(path: str):
    """POSIX: no permission. Windows: held open by a handle that shares nothing, as a backup or antivirus program can."""
    if WINDOWS:                                                  # pragma: no cover - Windows only
        import ctypes
        from ctypes import wintypes
        create = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
        create.restype = wintypes.HANDLE
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        handle = create(path, 0x80000000, 0, None, 3, 0x80, None)
        if handle == wintypes.HANDLE(-1).value:
            raise OSError("CreateFileW failed %d" % ctypes.get_last_error())
        try:
            yield
        finally:
            ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(handle))
    else:
        mode = stat.S_IMODE(os.stat(path).st_mode)
        os.chmod(path, 0)
        try:
            yield
        finally:
            os.chmod(path, mode)


@contextlib.contextmanager
def older_copy(path: str):
    """An older ``requests.sqlite``: the one from before the waiting request was made, which the ledger still records as added to the list. Made by
    removing that request's row from the copy (the seed leaves exactly one waiting). The file is put back byte for byte afterwards."""
    saved = {}
    for suffix in ("", "-wal", "-journal"):
        if os.path.exists(path + suffix):
            with open(path + suffix, "rb") as fh:
                saved[suffix] = fh.read()
    db = sqlite3.connect(path)
    try:
        removed = db.execute("DELETE FROM requests WHERE state = 'pending'").rowcount
        db.commit()
    finally:
        db.close()
    if removed != 1:
        raise RuntimeError(f"expected exactly one waiting request to remove from the copy, removed {removed}")
    try:
        yield
    finally:
        drop_logs(path)
        for suffix, data in saved.items():
            with open(path + suffix, "wb") as fh:
                fh.write(data)


@contextlib.contextmanager
def _removed(paths):
    """Each file removed, and put back byte for byte afterwards (the bytes are kept in memory, so nothing extra lies in the profile meanwhile)."""
    saved = []
    for p in paths:
        if not os.path.isfile(p):
            raise RuntimeError(f"{os.path.basename(p)} is not in the profile: this case would prove nothing")
        with open(p, "rb") as fh:
            saved.append((p, fh.read()))
    for p, _ in saved:
        os.remove(p)
    try:
        yield
    finally:
        for p, data in saved:
            with open(p, "wb") as fh:
                fh.write(data)


def ledger_missing(path: str):
    """``events.jsonl`` deleted; its checkpoint (``events.jsonl.anchor``), which vouches for the records it held, is kept."""
    return _removed([path])


def ledger_and_checkpoint_missing(path: str):
    """``events.jsonl`` and its checkpoint both deleted: nothing next to the ledger shows that it held records, only the list of requests does."""
    return _removed([path, path + ".anchor"])


HOLD = ("import sqlite3, sys\n"
        "db = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
        "db.execute('PRAGMA locking_mode=EXCLUSIVE'); db.execute('BEGIN EXCLUSIVE'); db.execute('SELECT COUNT(*) FROM sqlite_master').fetchone()\n"
        "print('held', flush=True); sys.stdin.read()\n")


@contextlib.contextmanager
def locked(path: str):
    """Another process holds the database exclusively. It is killed, not closed, so that releasing writes nothing."""
    holder = subprocess.Popen([getattr(sys, "_base_executable", "") or sys.executable, "-I", "-c", HOLD, path], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        line: "queue.Queue[bytes]" = queue.Queue()
        threading.Thread(target=lambda: line.put(holder.stdout.readline()), daemon=True).start()
        if line.get(timeout=60).strip() != b"held":
            raise RuntimeError("the lock holder did not take the lock")
        yield
    finally:
        holder.kill()
        holder.wait(timeout=60)


#: (case, file under the records folder, how it is damaged, can it be undone so that the same request waits again)
CASES = [
    ("requests.sqlite holds other bytes", "writes/requests.sqlite", garbage, False),
    ("requests.sqlite is empty", "writes/requests.sqlite", empty, False),
    ("requests.sqlite is missing", "writes/requests.sqlite", missing, False),
    ("requests.sqlite is a folder", "writes/requests.sqlite", a_folder, False),
    ("requests.sqlite is an older copy that lacks the waiting request", "writes/requests.sqlite", older_copy, True),
    ("apps.sqlite is empty", "writes/apps.sqlite", empty, False),
    ("apps.sqlite is missing", "writes/apps.sqlite", missing, False),
    ("the ledger's last record is cut", "writes/events.jsonl", cut_ledger, False),
    ("the ledger is missing and its checkpoint is kept", "writes/events.jsonl", ledger_missing, True),
    ("the ledger and its checkpoint are both missing", "writes/events.jsonl", ledger_and_checkpoint_missing, True),
    ("replay.db holds other bytes", "replay.db", garbage, False),
    ("replay.db is empty", "replay.db", empty, False),
    ("authority.db holds other bytes", "authority.db", garbage, False),
    ("requests.sqlite cannot be read", "writes/requests.sqlite", unreadable, True),
    ("requests.sqlite is locked by another program", "writes/requests.sqlite", locked, True),
]
#: the damage that is a context: made on entry and undone on exit, so that what the file held can be compared and the same request seen waiting again
UNDONE = (unreadable, locked, older_copy, ledger_missing, ledger_and_checkpoint_missing)
PROPERTIES = ("ends by itself with the launcher's error record and starts nothing", "explains it in words, names the file, and prints no crash trace",
              "says nowhere that nothing waits", "changes no file of the profile")


def one_start(sidecar: str, home: str, root: str, filename: str) -> dict:
    before = snapshot(root)
    s = Start(sidecar, home)
    code = None
    try:
        if not s.ready:
            code = s.ended()
        said = s.text() + json.dumps(s.record or {})
        started = s.ready
        if started:                                              # it started: record what it then claims, which is the failure that matters most
            try:
                person = s.sign_in()
                _, a = s.call("/api/approvals", headers=person)
                _, reply = s.call("/api/sidekick", {"ctx": {"project": "main"}, "text": "what needs me today?"}, person)
                said += "\n" + json.dumps(a) + "\n" + json.dumps(reply)
            except Exception as e:  # noqa: BLE001
                said += f"\n(could not ask: {e})"
    finally:
        s.stop()
    after = snapshot(root)
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    low = said.lower()
    return {
        PROPERTIES[0]: (not started and code not in (None, 0) and bool(s.record) and s.record.get("event") == "error" and s.record.get("code") == CODE,
                        f"started={started} exit={code} record={json.dumps(s.record)[:250]}"),
        PROPERTIES[1]: ((TITLE in low or (os.path.basename(filename).lower() in ("apps.sqlite", "dashboards.sqlite") and TITLE_DATA in low)) and os.path.basename(filename).lower() in low and "traceback (most recent call last)" not in low, said[-500:]),
        PROPERTIES[2]: (not any(p in low for p in NOTHING_WAITS), next((said[max(0, low.find(p) - 150): low.find(p) + 150] for p in NOTHING_WAITS if p in low), "")),
        PROPERTIES[3]: (not changed, f"changed: {changed[:8]}"),
    }


def run(sidecar, cases=CASES) -> None:
    """The control and each of ``cases`` on a fresh copy of one seeded profile; every row goes to ``RESULTS``."""
    base = tempfile.mkdtemp(prefix="aos-damaged-")
    try:
        master = os.path.join(base, "seed", "home")
        os.makedirs(master)
        pending = seed(sidecar, master)
        control = os.path.join(base, "control", "home")
        shutil.copytree(master, control)
        got = waiting(sidecar, control)
        check("control: an untouched copy of the profile starts and shows the same request waiting", got == ([pending], "ok"), got)
        for n, (name, relative, damage, undo) in enumerate(cases):
            if damage is unreadable and ROOT_USER and not WINDOWS:
                for prop in PROPERTIES:
                    unsupported(f"{name}: {prop}", "permissions do not stop root")
                unsupported(f"{name}: the same request waits again once the cause is undone", "permissions do not stop root")
                continue
            home = os.path.join(base, f"case{n}", "home")
            shutil.copytree(master, home)
            try:
                root = records_root(home)
                target = os.path.join(root, *relative.split("/"))
                if not os.path.isfile(target):
                    check(f"{name}: the record this case damages exists in the installed profile", False, relative)
                    continue
                pristine = None
                if damage in UNDONE:                             # a cause around the file: its content must be what it was before, seen once it is undone
                    pristine = snapshot(root)
                    holder = damage(target)
                else:
                    damage(target)
                    holder = contextlib.nullcontext()
                with holder:
                    first = one_start(sidecar, home, root, relative)
                    second = one_start(sidecar, home, root, relative)
                if pristine is not None:
                    now = snapshot(root)
                    changed = sorted(k for k in set(pristine) | set(now) if pristine.get(k) != now.get(k))
                    if changed:
                        first[PROPERTIES[3]] = (False, f"after the cause was undone, changed: {changed[:8]}")
                for prop in PROPERTIES:
                    ok = first[prop][0] and second[prop][0]
                    check(f"{name}: {prop}", ok, first[prop][1] if not first[prop][0] else second[prop][1])
                if undo:
                    got = waiting(sidecar, home)
                    check(f"{name}: the same request waits again once the cause is undone", got == ([pending], "ok"), got)
            except Exception as e:  # noqa: BLE001
                check(f"{name}: the case reached its end", False, f"{type(e).__name__}: {e}")
    except Exception as e:  # noqa: BLE001
        check("harness: the run reached its end", False, f"{type(e).__name__}: {e}")
    finally:
        for d, _, files in os.walk(base):
            for f in files:
                with contextlib.suppress(OSError):
                    os.chmod(os.path.join(d, f), 0o600)
        shutil.rmtree(base, ignore_errors=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--sidecar", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--only", action="append", default=[], help="run only the cases whose name contains this text (repeatable); a partial run never passes the gate")
    a = ap.parse_args(argv)
    try:
        run(os.path.abspath(a.sidecar), [c for c in CASES if not a.only or any(o in c[0] for o in a.only)])
    finally:
        counts = {k: sum(r["status"] == k for r in RESULTS) for k in ("pass", "fail", "unsupported")}
        os.makedirs(a.out, exist_ok=True)
        with open(os.path.join(a.out, "damaged-store.json"), "w", encoding="utf-8") as fh:
            json.dump({"platform": platform.platform(), "machine": platform.machine(), "summary": counts, "results": RESULTS}, fh, indent=1)
        print(f"DAMAGED STORE: {counts['pass']} passed, {counts['fail']} failed, {counts['unsupported']} unsupported")
    return 1 if counts["fail"] else 0


if __name__ == "__main__":
    sys.exit(main())
