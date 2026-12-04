"""An acceptance script that writes to a store the installed app has open must wait for the app's lock, not fail by chance.

Found in the second 0.1.10 candidate acceptance run (Linux AppImage, "Screens left OPEN follow what waits", open_screens_ui.mjs: 295 passed, 1 failed, "database is locked"): the
script opened the running app's store with node:sqlite, whose default is to fail at once. A harness defect, not a product defect (the app was right to hold its lock)."""
from __future__ import annotations

import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
ACC = REPO / "packaging" / "acceptance"
NODE = shutil.which("node")


def node_has_sqlite() -> bool:
    if not NODE:
        return False
    r = subprocess.run([NODE, "--no-warnings", "-e", "import('node:sqlite').then(()=>process.exit(0),()=>process.exit(1))"], capture_output=True)
    return r.returncode == 0


pytestmark = pytest.mark.skipif(not node_has_sqlite(), reason="node with node:sqlite (22.13 or later) is needed")


def holder(db: Path, seconds: float) -> subprocess.Popen:
    """Another process (the app) that holds the write lock of the store for ``seconds``."""
    code = textwrap.dedent(f"""
        const {{ DatabaseSync }} = await import('node:sqlite');
        const db = new DatabaseSync({str(db)!r});
        db.exec('BEGIN EXCLUSIVE'); console.log('locked');
        await new Promise((r) => setTimeout(r, {int(seconds * 1000)}));
        db.exec('COMMIT'); db.close();
    """)
    p = subprocess.Popen([NODE, "--no-warnings", "--input-type=module", "-e", code], stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "locked"
    return p


def make_store(tmp_path: Path) -> Path:
    db = tmp_path / "requests.sqlite"
    code = textwrap.dedent(f"""
        const {{ DatabaseSync }} = await import('node:sqlite');
        const db = new DatabaseSync({str(db)!r});
        db.exec("CREATE TABLE requests (id TEXT PRIMARY KEY, expires REAL)"); db.exec("INSERT INTO requests VALUES ('a', 9999999999)"); db.close();
    """)
    subprocess.run([NODE, "--no-warnings", "--input-type=module", "-e", code], check=True)
    return db


def run_write(db: Path, use_helper: bool) -> subprocess.CompletedProcess:
    body = (f"import {{ writeRetrying }} from {str(ACC / 'sqlite_busy.mjs')!r};\n"
            f"const n = await writeRetrying(DatabaseSync, {str(db)!r}, (d) => d.prepare('UPDATE requests SET expires = ? WHERE id = ?').run(1, 'a').changes);\n"
            if use_helper else
            f"const d = new DatabaseSync({str(db)!r}); const n = d.prepare('UPDATE requests SET expires = ? WHERE id = ?').run(1, 'a').changes; d.close();\n")
    code = "const { DatabaseSync } = await import('node:sqlite');\n" if not use_helper else "import { DatabaseSync } from 'node:sqlite';\n"
    code += body + "console.log('changes', Number(n));\n"
    return subprocess.run([NODE, "--no-warnings", "--input-type=module", "-e", code], capture_output=True, text=True, timeout=60)


def test_the_plain_write_that_the_script_used_to_make_fails_while_the_app_holds_the_lock(tmp_path):
    db = make_store(tmp_path)
    h = holder(db, 2.0)
    try:
        r = run_write(db, use_helper=False)
    finally:
        h.wait(timeout=30)
    assert r.returncode != 0 and "database is locked" in r.stderr       # the defect, shown: without the helper the write fails


def test_the_write_waits_for_the_lock_and_succeeds_once_it_is_released(tmp_path):
    db = make_store(tmp_path)
    h = holder(db, 2.0)
    t = time.monotonic()
    try:
        r = run_write(db, use_helper=True)
    finally:
        h.wait(timeout=30)
    assert r.returncode == 0 and "changes 1" in r.stdout, r.stderr
    assert time.monotonic() - t >= 1.0                                    # it really waited for the holder


def test_an_error_that_is_not_a_lock_is_never_retried(tmp_path):
    db = tmp_path / "x.sqlite"
    db.write_bytes(b"this is not a database" * 50)
    code = (f"import {{ DatabaseSync }} from 'node:sqlite';\nimport {{ writeRetrying }} from {str(ACC / 'sqlite_busy.mjs')!r};\n"
            f"const t = Date.now(); try {{ await writeRetrying(DatabaseSync, {str(db)!r}, (d) => d.prepare('UPDATE requests SET expires = 1').run()); }} catch (e) {{ console.log('threw', Date.now() - t < 3000); }}\n")
    r = subprocess.run([NODE, "--no-warnings", "--input-type=module", "-e", code], capture_output=True, text=True, timeout=60)
    assert "threw true" in r.stdout, (r.stdout, r.stderr)


def test_the_open_screens_script_writes_through_the_helper_and_not_directly():
    s = (ACC / "open_screens_ui.mjs").read_text(encoding="utf-8")
    assert "writeRetrying(DatabaseSync, file" in s and "new DatabaseSync(file)" not in s
