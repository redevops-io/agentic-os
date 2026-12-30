#!/usr/bin/env python3
"""Attach to the Firefox the app opened (started with MOZ_MARIONETTE=1, Marionette port 2828) and drive the app's pages as the user sees them.

    browser.py OUT 'python code using d (WebDriver), text(), shot(name), go(route), click_text(t), fill(label, value), wait_text(t), sweep(prefix)'
    browser.py OUT --file STEPS.py

It never starts its own browser: the page is the one "Start & open" opened in the user's default browser (on Ubuntu the snap Firefox; a page that
browser cannot open is a finding, not a harness problem). shot(name) keeps the whole screen (OUT/shots/NAME.png, ImageMagick import), the page
(NAME-page.png) and its address and text (NAME.txt, one-time codes redacted). sweep(prefix) opens every sidebar section and every tab in it and
writes OUT/shots/PREFIX-sweep.json. Needs python3-selenium and geckodriver (GECKODRIVER, default /snap/bin/geckodriver).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.firefox.service import Service

REDACT = re.compile(r"#(lc|tx)=[A-Za-z0-9_-]+")


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    out = argv[0]
    code = open(argv[2], encoding="utf-8").read() if argv[1] == "--file" else argv[1]
    shots = os.path.join(out, "shots")
    os.makedirs(shots, exist_ok=True)
    svc = Service(executable_path=os.environ.get("GECKODRIVER", "/snap/bin/geckodriver"),
                  service_args=["--connect-existing", "--marionette-port", os.environ.get("MARIONETTE_PORT", "2828")])
    d = webdriver.Firefox(service=svc, options=webdriver.FirefoxOptions())

    def text():
        return d.find_element(By.TAG_NAME, "body").text

    def shot(name, page=True):
        subprocess.run(["import", "-window", "root", os.path.join(shots, f"{name}.png")], check=False)
        if page:
            d.save_screenshot(os.path.join(shots, f"{name}-page.png"))
        with open(os.path.join(shots, f"{name}.txt"), "w", encoding="utf-8") as f:
            f.write(REDACT.sub(r"#\1=<redacted>", d.current_url) + "\n\n" + REDACT.sub(r"#\1=<redacted>", text()))
        return name

    def go(route, wait=3):
        base = d.current_url.split("#")[0]
        d.get(base + route if route.startswith("#") else route)
        time.sleep(wait)

    def controls(t):
        xp = f"//*[self::button or self::a or self::summary or self::label or @role='button' or @role='tab'][contains(normalize-space(.), {t!r})]"
        return [x for x in d.find_elements(By.XPATH, xp) if x.is_displayed()]

    def click_text(t, i=0, wait=2):
        e = controls(t)[i]
        d.execute_script("arguments[0].scrollIntoView({block:'center'})", e)
        e.click()
        time.sleep(wait)
        return e

    def fill(label, value):
        """Type into the input labelled LABEL (label text or aria-label). Never pass a key here as a literal: read it from a file in the code."""
        e = d.find_element(By.XPATH, f"//label[contains(normalize-space(.), {label!r})]//input | //input[@aria-label={label!r}] | "
                                     f"//input[@id=//label[contains(normalize-space(.), {label!r})]/@for]")
        e.send_keys(Keys.CONTROL, "a")
        e.send_keys(Keys.DELETE)
        e.send_keys(value)
        return e

    def wait_text(t, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            if t in text():
                return True
            time.sleep(0.5)
        return False

    def live():
        """The newest tab of the app that is not marked dead ("(?)" in its title)."""
        for h in reversed(d.window_handles):
            d.switch_to.window(h)
            if not d.title.startswith("(?)"):
                return d.title
        return None

    def sweep(prefix="S"):
        found = []

        def side():
            return [b for b in d.find_elements(By.CSS_SELECTOR, "nav button, aside button, nav a") if b.text.strip()]

        def tabs():
            return [t for t in d.find_elements(By.CSS_SELECTOR, "main [role=tab], main [role=tablist] button") if t.is_displayed() and t.text.strip()]

        names = [b.text.strip().split("\n")[-1] for b in side()]
        for i, n in enumerate(names):
            match = [x for x in side() if x.text.strip().split("\n")[-1] == n]
            if not match:
                found.append({"view": n, "error": "gone from the sidebar"})
                continue
            match[0].click()
            time.sleep(3)
            name = f"{prefix}-{i:02d}-{re.sub(r'[^a-z0-9]+', '-', n.lower()).strip('-')}"
            shot(name)
            alerts = [e.text for e in d.find_elements(By.CSS_SELECTOR, "[role=alert], .error") if e.text.strip()]
            found.append({"view": n, "shot": name, "alerts": alerts[:5], "loading": "Loading" in text()})
            for j, tn in enumerate([t.text.strip() for t in tabs()]):
                try:
                    [x for x in tabs() if x.text.strip() == tn][0].click()
                    time.sleep(2.5)
                    tname = f"{name}-{j:02d}-{re.sub(r'[^a-z0-9]+', '-', tn.lower()).strip('-')[:30]}"
                    shot(tname)
                    found.append({"view": n, "tab": tn, "shot": tname, "loading": "Loading" in text()})
                except Exception as e:                     # recorded, the sweep goes on
                    found.append({"view": n, "tab": tn, "error": str(e)[:200]})
        with open(os.path.join(shots, f"{prefix}-sweep.json"), "w", encoding="utf-8") as f:
            json.dump(found, f, indent=1)
        return found

    if os.environ.get("UI_AUDIT_NOLIVE") != "1":
        live()
    try:
        exec(code, {"d": d, "By": By, "Keys": Keys, "time": time, "os": os, "re": re, "json": json, "text": text, "shot": shot, "go": go,
                    "click_text": click_text, "fill": fill, "wait_text": wait_text, "live": live, "sweep": sweep, "OUT": out})
    finally:
        try:
            d.service.stop()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
