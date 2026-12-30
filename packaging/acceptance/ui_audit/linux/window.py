#!/usr/bin/env python3
"""Drive the real launcher window on Linux through WebDriver: tauri-driver -> WebKitWebDriver, in the audited desktop session.

    window.py OUT APP 'python code using w (WebDriver), wtext(), wshot(name), wclick(text), wait_w(text)'
    window.py OUT APP --file STEPS.py

APP is the installed program: /usr/bin/agentic-r0prime (deb) or the AppImage file (run with its own runtime). tauri-driver starts the app; the
session ends with the code (KEEP=1 leaves it running). Each wshot(name) keeps the whole screen (OUT/shots/NAME-screen.png, what the user sees), the
window's own view (OUT/shots/NAME.png) and the window's text (OUT/shots/NAME.txt). Needs: tauri-driver (cargo install tauri-driver), the
webkit2gtk WebDriver (/usr/bin/WebKitWebDriver, package webkit2gtk-driver), python3-selenium, ImageMagick. Paths: TAURI_DRIVER, NATIVE_DRIVER.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.options import ArgOptions


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) < 3:
        print(__doc__, file=sys.stderr)
        return 2
    out, app = argv[0], argv[1]
    code = open(argv[3], encoding="utf-8").read() if argv[2] == "--file" else argv[2]
    shots = os.path.join(out, "shots")
    os.makedirs(shots, exist_ok=True)
    tauri = os.environ.get("TAURI_DRIVER") or shutil.which("tauri-driver") or os.path.expanduser("~/.cargo/bin/tauri-driver")
    native = os.environ.get("NATIVE_DRIVER", "/usr/bin/WebKitWebDriver")
    td = subprocess.Popen([tauri, "--port", "4444", "--native-driver", native], stdout=open(os.path.join(out, "tauri-driver.log"), "a"), stderr=subprocess.STDOUT)
    time.sleep(2)
    o = ArgOptions()
    o.set_capability("browserName", "wry")
    o.set_capability("tauri:options", {"application": app})
    w = webdriver.Remote("http://127.0.0.1:4444", options=o)

    def wtext():
        return w.find_element(By.TAG_NAME, "body").text

    def wshot(name):
        subprocess.run(["import", "-window", "root", os.path.join(shots, f"{name}-screen.png")], check=False)
        w.save_screenshot(os.path.join(shots, f"{name}.png"))
        with open(os.path.join(shots, f"{name}.txt"), "w", encoding="utf-8") as f:
            f.write(wtext())
        return name

    def wclick(text, i=0, wait=2):
        xp = f"//*[self::button or self::a or self::summary or self::label][contains(normalize-space(.), {text!r})]"
        e = [x for x in w.find_elements(By.XPATH, xp) if x.is_displayed()][i]
        w.execute_script("arguments[0].scrollIntoView({block:'center'})", e)
        e.click()
        time.sleep(wait)

    def wait_w(text, timeout=60):
        end = time.time() + timeout
        while time.time() < end:
            if text in wtext():
                return True
            time.sleep(0.5)
        return False

    try:
        time.sleep(3)
        exec(code, {"w": w, "By": By, "time": time, "os": os, "wtext": wtext, "wshot": wshot, "wclick": wclick, "wait_w": wait_w, "OUT": out})
    finally:
        if os.environ.get("KEEP") != "1":
            try:
                w.quit()
            except Exception:
                pass
            td.terminate()
    return 0


if __name__ == "__main__":
    sys.exit(main())
