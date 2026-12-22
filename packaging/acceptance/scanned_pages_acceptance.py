#!/usr/bin/env python3
"""Acceptance of scanned PDF pages against an INSTALLED sidecar: native default, the optional document worker, restart, revocation,
replacement and fallback.

    python3 packaging/acceptance/scanned_pages_acceptance.py --sidecar PATH --fixtures DIR --worker-socket SOCK --out DIR

Standard library only; driven like user_context_acceptance.py (a throwaway profile, the person's launch code, session and CSRF).
``--fixtures`` holds four synthetic PDFs: ``mixed.pdf`` (pages 1, 4 and 5 with a text layer; page 2 a scanned page with formulas, page 3 a
scanned table whose Pinebrook line is LX2139 / 2354.54), ``scanned.pdf`` (every page scanned; page 1's Pinebrook line is LX2137 / 1823.45),
``text.pdf`` (text layer only) and ``replacement.pdf`` (``mixed.pdf`` with page 3 replaced by another scanned table; Pinebrook LX9056 / 400.90).
``--worker-socket`` is the socket of a running Context Runtime 0.7.5 Granite Docling worker (deploy/docling), set up by the operator; the
harness never starts, stops or installs it. The result is DIR/scanned-pages-acceptance.json; exit status 0 only if every check passed.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from user_context_acceptance import RESULTS, Capture, Sidecar, check  # noqa: E402

ENV_SOCKET = "AGENTIC_OS_DOCUMENT_WORKER_SOCKET"


def passages(r) -> str:
    return " ".join(c.get("passage", "") for c in (r.get("citations") or [])) if isinstance(r, dict) else ""


def locators(r) -> list:
    return [c.get("locator", "") for c in (r.get("citations") or [])] if isinstance(r, dict) else []


class DeadWorker:
    """A socket that accepts and closes at once: a worker that died after the app was set up to use it."""

    def __init__(self, path: str):
        self.path, self.s = path, socket.socket(socket.AF_UNIX)
        self.s.bind(path)
        self.s.listen(8)
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                c, _ = self.s.accept()
                c.close()
            except OSError:
                return

    def close(self):
        self.s.close()
        try:
            os.unlink(self.path)
        except OSError:
            pass


def register(sc: Sidecar, folder: str):
    sc.http("POST", "/api/sources/propose", {"project_id": "main", "text": f'use the files in "{folder}" as context'})
    s, reg = sc.http("POST", "/api/sources/confirm", {"project_id": "main", "confirmed_by": "acceptance", "sources": [{"kind": "files", "location": folder}]})
    stats = (reg[0].get("stats") if s == 200 and isinstance(reg, list) and reg else {}) or {}
    sid = reg[0].get("source_id") if s == 200 and isinstance(reg, list) and reg else ""
    return s, stats, sid, reg


def child_limits(sc: Sidecar) -> dict:
    st = sc.http("GET", "/api/context/state")[1]
    return (st.get("knowledge") or {}) if isinstance(st, dict) else {}


def run(binary: str, fixtures: str, worker_socket: str, out: str) -> int:
    root = tempfile.mkdtemp(prefix="aos-scan-", dir="/tmp" if os.path.isdir("/tmp") else None)   # short: a Unix socket path must fit
    os.chmod(root, 0o700)
    home = os.path.join(root, "home")
    os.makedirs(home)
    cap = Capture()
    base_env = {"SIDEKICK_MODEL_BASE_URL": cap.url}
    ask = None
    sc = Sidecar(binary, home, base_env)
    timings = {}
    try:
        def make_folder(name: str, files: dict) -> str:
            d = os.path.join(home, name)
            os.makedirs(d, exist_ok=True)
            for dst, src in files.items():
                shutil.copyfile(os.path.join(fixtures, src), os.path.join(d, dst))
            return d

        scans = make_folder("scans", {"mixed.pdf": "mixed.pdf", "scanned.pdf": "scanned.pdf"})
        clean = make_folder("reading", {"text.pdf": "text.pdf"})

        # ── 1. native extraction is the default ─────────────────────────────────────────────────────────────
        sc.start()
        ask = lambda q: sc.http("POST", "/api/sidekick", {"ctx": {"project": "main"}, "text": q})[1]
        k0 = child_limits(sc)
        t = time.time()
        s, st_n, sid_n, reg = register(sc, scans)
        timings["register_native_s"] = round(time.time() - t, 2)
        partial = st_n.get("index_partially_read") or []
        check("SP-1 native default: the mixed PDF is read except its scanned pages, which are named with their numbers",
              s == 200 and partial == [{"file": "mixed.pdf", "unread_pages": [2, 3], "unread_page_count": 2}] and "document_worker" not in st_n,
              json.dumps(st_n)[:300])
        check("SP-1 native default: the fully scanned PDF is not read (no_text_layer), as before",
              (st_n.get("index_skipped") or {}).get("no_text_layer") == 1, json.dumps(st_n.get("index_skipped")))
        r = ask("Amount USD for Pinebrook LX2139")
        w = r.get("contract_facts_withheld") or {}
        check("SP-1 native default: nothing from the partly read folder is quoted, and the answer says which file was partly read and how to read it",
              not r.get("citations") and "2354.54" not in json.dumps(r) and "Partly read" in r.get("text", "") and "mixed.pdf" in r.get("text", "")
              and "document worker" in r.get("text", "") and any(u.get("why") == "pages_unread" for u in w.get("unread", [])), r.get("text", "")[:240])
        s, st_c, sid_c, _ = register(sc, clean)
        r = ask("probability of rejecting H0 maximum number of peeks")
        check("SP-1 native default: a folder read in full is still quoted, with its page", s == 200 and "peeks" in passages(r) and any("text.pdf p." in x for x in locators(r)),
              json.dumps(locators(r))[:200])
        sc.http("POST", "/api/sources/remove", {"project_id": "main", "source_id": sid_c})
        sc.stop()

        # ── 2. the optional Granite Docling worker ─────────────────────────────────────────────────────────
        sc = Sidecar(binary, home, {**base_env, ENV_SOCKET: worker_socket, "AGENTIC_OS_DOCUMENT_WORKER_TIMEOUT": "120"})
        sc.start()
        k1 = child_limits(sc)
        listing = sc.http("GET", "/api/projects/main/sources")[1]
        r = ask("Amount USD for Pinebrook LX2139")
        # ── 5a. restart: the registration is gone, and the person is not shown the old answer ─────────────────
        check("SP-5 restart: registrations are session-scoped (by design): after a restart none is listed and nothing of the earlier index answers",
              isinstance(listing, list) and not any(x.get("location", "").endswith("scans") for x in listing) and "2354.54" not in json.dumps(r) and not r.get("citations")
              and "No folder is registered in this session" in r.get("text", "") and "Register one again" in r.get("text", ""),
              f"{len(listing) if isinstance(listing, list) else listing} | {r.get('text', '')[:200]}")
        t = time.time()
        s, st_w, sid_w, _ = register(sc, scans)
        timings["register_worker_s"] = round(time.time() - t, 2)
        dw = st_w.get("document_worker") or {}
        check("SP-2 the worker reads the scanned pages: nothing is partly read, and the report says how many pages it read",
              s == 200 and not st_w.get("index_partially_read") and dw.get("configured") is True and dw.get("pages_read", 0) >= 3 and st_w.get("indexed") == 2,
              json.dumps(st_w)[:300])
        r = ask("Amount USD for Pinebrook LX2139")
        check("SP-3/4 a scanned table inside a mixed PDF answers, quoted from its ORIGINAL page", "2354.54" in passages(r) and "mixed.pdf p.3" in locators(r) and r.get("extractive") is True,
              json.dumps(locators(r)) + " " + r.get("text", "")[:120])
        check("SP-4 the table keeps its structure (rows and columns)", "| Pinebrook" in passages(r) and "Amount USD" in passages(r), passages(r)[:200])
        r = ask("nominal alpha level and power of the replication study")
        check("SP-4 a scanned page with formulas answers with the formulas, quoted from its original page", "\\alpha" in passages(r) and "mixed.pdf p.2" in locators(r),
              json.dumps(locators(r)) + " " + passages(r)[:160])
        r = ask("Amount USD for Pinebrook LX2137")
        check("SP-3 a fully scanned PDF is read too", "1823.45" in passages(r) and "scanned.pdf p.1" in locators(r), json.dumps(locators(r)))
        r = ask("Invoice LX9017")
        check("SP-3 the text-layer pages of the mixed PDF keep their own page", any("mixed.pdf p.1" in x for x in locators(r)), json.dumps(locators(r)))

        # ── 5b. replacement: the changed document is read again, the old page is not served ────────────────────
        shutil.copyfile(os.path.join(fixtures, "replacement.pdf"), os.path.join(scans, "mixed.pdf"))
        new, deadline = {}, time.time() + 180
        while time.time() < deadline:
            new = ask("Amount USD for Pinebrook LX9056")
            if "400.90" in passages(new):
                break
            time.sleep(1)
        old = ask("Amount USD for Pinebrook LX2139")
        at3 = lambda r: " ".join(c.get("passage", "") for c in (r.get("citations") or []) if c.get("locator", "") == "mixed.pdf p.3")
        check("SP-5 document replacement: the new scanned page answers at its page, the replaced one no longer does",
              "400.90" in at3(new) and "LX2139" not in at3(old) and "2354.54" not in at3(old), json.dumps(locators(new)) + " | " + at3(old)[:120])

        # ── 5c. revocation ─────────────────────────────────────────────────────────────────────────────────
        sc.http("POST", "/api/sources/remove", {"project_id": "main", "source_id": sid_w})
        r = ask("Amount USD for Pinebrook LX9056")
        check("SP-5 access revocation: Remove ends the answer at once", "400.90" not in json.dumps(r) and not r.get("citations"), r.get("text", "")[:160])
        leftovers = [os.path.join(dp, f) for dp, _d, fs in os.walk(os.path.join(home, "tmp")) for f in fs if f.endswith((".db", ".facts", "-wal", "-journal"))]
        check("SP-5 revocation drops the derived index (no index file of the removed folder remains)", leftovers == [], json.dumps(leftovers)[:200])
        sc.stop()
        leftovers = [os.path.join(dp, f) for dp, _d, fs in os.walk(os.path.join(home, "tmp")) for f in fs if f.endswith((".db", ".facts", "-wal", "-journal"))]
        check("SP-5 after quitting, no index file is left in the profile's temporary directory", leftovers == [], json.dumps(leftovers)[:200])

        # ── 6. fallback when Granite is unavailable ──────────────────────────────────────────────────────────
        shutil.copyfile(os.path.join(fixtures, "mixed.pdf"), os.path.join(scans, "mixed.pdf"))
        missing = os.path.join(root, "gone.sock")
        sc = Sidecar(binary, home, {**base_env, ENV_SOCKET: missing})
        sc.start()
        s, st_m, sid_m, _ = register(sc, scans)
        dw = st_m.get("document_worker") or {}
        check("SP-6 a worker that is not running: the folder is read natively, the pages are reported unread, and the report says why",
              s == 200 and dw.get("configured") is False and "does not exist" in dw.get("problem", "")
              and (st_m.get("index_partially_read") or [{}])[0].get("unread_pages") == [2, 3], json.dumps(st_m)[:300])
        sc.http("POST", "/api/sources/remove", {"project_id": "main", "source_id": sid_m})
        sc.stop()
        dead = DeadWorker(os.path.join(root, "dead.sock"))
        try:
            sc = Sidecar(binary, home, {**base_env, ENV_SOCKET: dead.path})
            sc.start()
            t = time.time()
            s, st_d, sid_d, _ = register(sc, scans)
            timings["register_dead_worker_s"] = round(time.time() - t, 2)
            dw = st_d.get("document_worker") or {}
            check("SP-6 a worker that fails mid-way: no page is invented, the pages stay unread and named, and registration still completes",
                  s == 200 and dw.get("configured") is True and dw.get("pages_read") == 0 and set(dw.get("outcomes") or {}) - {"ok"}
                  and (st_d.get("index_partially_read") or [{}])[0].get("unread_pages") == [2, 3] and timings["register_dead_worker_s"] < 60, json.dumps(st_d)[:300])
            r = ask("Amount USD for Pinebrook LX2139")
            check("SP-6 and the answer says the file was partly read", "Partly read" in r.get("text", "") and "2354.54" not in json.dumps(r), r.get("text", "")[:160])
            sc.stop()
        finally:
            dead.close()

        # ── 7. desktop memory limits unchanged ───────────────────────────────────────────────────────────────
        caps = [k.get("child_memory_cap_bytes") or (k.get("extraction") or {}).get("memory_cap_bytes") for k in (k0, k1)]
        check("SP-7 the extraction child's memory limit is the same with and without the worker", caps[0] == caps[1] and caps[0] is not None,
              json.dumps({"native": k0, "worker": k1})[:300])
        check("SP-7 no configured model endpoint was called", cap.completions == [] and cap.other == [], f"{len(cap.completions)} {len(cap.other)}")
    except Exception as e:  # noqa: BLE001 - reported, the run fails
        check("SP-run the acceptance ran to the end", False, f"{type(e).__name__}: {e}")
    finally:
        try:
            sc.stop()
        except Exception:  # noqa: BLE001
            pass
        cap.close()
        shutil.rmtree(root, ignore_errors=True)
    os.makedirs(out, exist_ok=True)
    ok = all(r["ok"] for r in RESULTS)
    with open(os.path.join(out, "scanned-pages-acceptance.json"), "w") as f:
        json.dump({"ok": ok, "sidecar": binary, "timings": timings, "checks": RESULTS}, f, indent=2)
    print(("PASSED " if ok else "FAILED ") + f"{sum(r['ok'] for r in RESULTS)}/{len(RESULTS)}", flush=True)
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--sidecar", required=True)
    ap.add_argument("--fixtures", required=True)
    ap.add_argument("--worker-socket", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    return run(a.sidecar, a.fixtures, a.worker_socket, a.out)


if __name__ == "__main__":
    sys.exit(main())
