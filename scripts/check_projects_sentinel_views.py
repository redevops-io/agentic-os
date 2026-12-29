"""Read-only Projects + real Sentinel fixture drill on isolated loopback services.

Run from the Agentic OS root with PYTHONPATH=.:apps and PROJECTS_CHECKOUT
pointing to a Projects checkout built with VITE_PROJECTS_API=/ npm run build.
The caller needs Playwright + Chromium. The root venv starts both ASGI apps.
Each run uses separate random credentials and discards local state.
"""

import json
import os
import secrets
import socket
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

from tests._products_fakes import write_registry

pj = Path(os.environ["PROJECTS_CHECKOUT"])
out = Path("artifacts/interactive-views/candidate")
out.mkdir(parents=True, exist_ok=True)


def port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def get(url, token=None):
    headers = {"X-Control-Token": token} if token else {}
    with urllib.request.urlopen(
        urllib.request.Request(url, headers=headers), timeout=3
    ) as r:
        return json.load(r)


def wait(url, token=None):
    for _ in range(90):
        try:
            return get(url, token)
        except OSError:
            time.sleep(0.25)
    raise RuntimeError(url)


with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
    password = secrets.token_hex(16)
    token = secrets.token_hex(32)
    operator = secrets.token_hex(32)
    x, y = port(), port()
    base = f"http://127.0.0.1:{x}"
    projects = f"http://127.0.0.1:{y}"
    registry = write_registry(Path(tmp), base)
    (Path(tmp) / "secrets/service").write_text(token)
    env = {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR") if k in os.environ}
    env.update(PYTHONPATH=".:apps")
    args = [
        ".venv/bin/python",
        "-m",
        "uvicorn",
        "--host",
        "127.0.0.1",
        "--log-level",
        "warning",
        "--port",
    ]
    svc = subprocess.Popen(
        [*args, str(x), "edge-sentinel.app:app"],
        env=dict(
            env,
            AGENTIC_OS_CONTROL_TOKEN=token,
            EDGE_SENTINEL_DEMO="1",
            SENTINEL_BIND_HOST="127.0.0.1",
            SENTINEL_STATE_DIR=tmp,
            SENTINEL_UI="1",
            SENTINEL_BASIC_AUTH_USER="audit",
            SENTINEL_BASIC_AUTH_PASS=password,
            SENTINEL_BLOCK_ENABLED="0",
            SENTINEL_REQUIRE_AUTH="1",
        ),
    )
    prj = subprocess.Popen(
        [*args, str(y), "agentic_os.projects_api:create_app", "--factory"],
        env=dict(
            env,
            AGENTIC_OS_CONTROL_TOKEN=operator,
            AGENTIC_OS_PRODUCTS=registry,
            AGENTIC_OS_WRITES_DIR=tmp,
            PROJECTS_UI_DIR=str(pj / "dist"),
        ),
    )
    try:
        assert wait(base + "/health")["demo"]["enabled"]
        cases = wait(base + "/api/v1/cases", token)["items"]
        cid = cases[0]["case_id"]
        print(cid, wait(projects + "/api/products")["products"][0]["ready"], flush=True)
        b = pw.chromium.launch()
        results = []
        for w in [1440, 834, 390, 320]:
            pg = b.new_page(
                viewport={"width": w, "height": 900},
                color_scheme="light" if w in (320, 834) else "dark",
            )
            pg.route(
                projects + "/**",
                lambda r: r.continue_(
                    headers={**r.request.headers, "Authorization": "Bearer " + operator}
                ),
            )
            pg.set_default_timeout(10000)
            errors = []
            writes = []
            pg.on(
                "response",
                lambda r: print("error", r.status, r.url) if r.status >= 400 else None,
            )
            pg.on(
                "console",
                lambda m, errors=errors: (
                    errors.append(m.text[:200]) if m.type == "error" else None
                ),
            )
            pg.on("pageerror", lambda e, errors=errors: errors.append(str(e)))
            pg.on(
                "request",
                lambda r, writes=writes: (
                    writes.append(r.method + " " + r.url) if r.method != "GET" else None
                ),
            )
            pg.goto(projects)
            pg.keyboard.press("Meta+k")
            pg.wait_for_timeout(600)
            if not pg.locator("aside.sk.open").count():
                pg.keyboard.press("Control+k")
            pg.locator("aside.sk.open input").fill("show security case " + cid)
            pg.locator("aside.sk.open input").press("Enter")
            pg.get_by_role("button", name="Investigate case").click()
            pg.locator("[data-step=investigate]").click()
            pg.locator(".iv-select").first.click()
            assert pg.locator(".iv-head code").text_content() == cid
            pg.screenshot(path=str(out / f"projects-{w}.png"))
            pg.evaluate((pj / "node_modules/axe-core/axe.min.js").read_text())
            violations = pg.evaluate(
                "async()=> (await axe.run(document.querySelector('.iv-pane'), {runOnly:{type:'tag',values:['wcag2a','wcag2aa','wcag21aa']}})).violations.map(x=>[x.id,x.nodes.map(n=>n.target)])"
            )
            pg.get_by_role("button", name="Ask Sidekick", exact=True).click()
            pg.locator(".iv-body p").filter(has_text="Sidekick ·").wait_for()
            pg.locator(".iv-select[aria-pressed=true]").wait_for()
            pg.locator(".iv-back").click()
            assert cid in pg.locator("aside.sk.open .msg.sk").last.inner_text()
            pg.get_by_role("button", name="Return to step").click()
            pg.locator("[data-step=investigate][aria-current=step]").wait_for()
            pg.reload()
            pg.locator("[data-step=investigate][aria-current=step]").wait_for()
            pg.locator(".iv-select[aria-pressed=true]").wait_for()
            pg.locator(".iv-body p").filter(has_text="Sidekick ·").wait_for()
            with pg.context.expect_page() as popup:
                pg.get_by_role("button", name="Open in source console").click()
            local = popup.value
            local.set_default_timeout(10000)
            local.get_by_label("User name").fill("audit")
            local.get_by_label("Password").fill(password)
            local.get_by_role("button", name="Sign in").click()
            local.get_by_role("button", name="Investigate case").click()
            assert local.locator(".iv-head code").text_content() == cid
            assert local.url.startswith(base + "/ui/cases/" + cid + "?")
            local.locator("[data-step=investigate]").click()
            local.locator(".iv-select").first.click()
            preview = local.locator(".iv-detail pre")
            preview.wait_for()
            assert "unavailable" not in preview.inner_text().lower()
            local.screenshot(path=str(out / f"projects-source-{w}.png"))
            local.close()
            result = {
                "width": w,
                "version": b.version,
                "errors": errors,
                "writes": writes,
                "case": cid,
                "overflow": pg.evaluate(
                    "document.documentElement.scrollWidth - innerWidth"
                ),
                "violations": violations,
            }
            print(result, flush=True)
            results.append(result)
            assert not errors and not violations and result["overflow"] == 0
            assert writes == ["POST " + projects + "/api/sidekick"] * 2
            pg.close()
        (out / "projects.json").write_text(json.dumps(results, indent=2))
        b.close()
    except Exception:
        if "pg" in locals():
            print(pg.url, errors)
        raise
    finally:
        for p in [svc, prj]:
            p.terminate()
            p.wait()
