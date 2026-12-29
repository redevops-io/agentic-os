"""The real launcher window, driven through WebDriver (tauri-driver) on the operating system it was installed on.

    python launcher_gui.py <path to the installed launcher executable> <result.json>
    needs: tauri-driver on PATH, the platform's native WebDriver (Linux: WebKitWebDriver from webkit2gtk-driver, under a display such as
    xvfb; Windows: msedgedriver matching the WebView2 runtime, path in NATIVE_DRIVER), and the `selenium` package.

What is clicked is the window a person sees: Check this device, Start & open, Stop, About / Legal. What is checked is what those buttons
did to the machine: a control plane listening on loopback that refuses a caller without the session, gone again after Stop, and nothing
left running after the window is closed. macOS has no WebDriver for its system web view; there the launcher is covered by its own
harness (packaging/acceptance/macos-r0prime/gui) and this script reports UNSUPPORTED instead of pretending.
"""
import json, os, platform, re, socket, subprocess, sys, tempfile, time, urllib.error, urllib.request

app, out = sys.argv[1], sys.argv[2]
results = []; T0 = time.time()
#: the WebView2 runtime the launcher's web view loaded (Windows), read from its browser process while the window is open
webview2_runtime = {}


def record(name, status, detail=""):
    results.append({"name": name, "status": status, "detail": str(detail)[:900]})
    print(f"{status:<12}{name}" + (f"  | {str(detail)[:800]}" if detail else "").replace("\n", " / "), flush=True)


class NotTested(Exception):
    """The run could not exercise what the check names: recorded UNSUPPORTED with the reason, never as a pass."""


def check(name, fn):
    try:
        record(name, "PASS", fn() or "")
    except NotTested as e:
        record(name, "UNSUPPORTED", str(e))
    except Exception as e:  # noqa: BLE001
        record(name, "FAIL", f"{type(e).__name__}: {e}")


def finish():
    s = {"pass": sum(r["status"] == "PASS" for r in results), "fail": sum(r["status"] == "FAIL" for r in results),
         "unsupported": sum(r["status"] == "UNSUPPORTED" for r in results), "seconds": round(time.time() - T0, 1)}
    json.dump({"platform": platform.platform(), "machine": platform.machine(), "launcher": app, "summary": s, "results": results,
               **({"webview2_runtime": webview2_runtime} if webview2_runtime else {})}, open(out, "w"), indent=1)
    print(json.dumps(s)); sys.exit(1 if s["fail"] else 0)


if sys.platform == "darwin":
    record("the launcher window is driven through WebDriver", "UNSUPPORTED", "macOS has no WebDriver for WKWebView; see packaging/acceptance/macos-r0prime/gui")
    finish()

from selenium import webdriver  # noqa: E402
from selenium.webdriver.common.by import By  # noqa: E402
from selenium.webdriver.common.options import ArgOptions  # noqa: E402
from selenium.webdriver.support.ui import WebDriverWait  # noqa: E402

home = tempfile.mkdtemp(prefix="aa-gui-")
stub = os.path.join(home, "bin"); os.makedirs(stub)
opened = os.path.join(home, "opened.txt")
env = dict(os.environ)
if sys.platform.startswith("linux"):                     # a throwaway profile. On Windows the launcher resolves its folders through the
    env.update(HOME=home, XDG_STATE_HOME=os.path.join(home, "state"), XDG_DATA_HOME=os.path.join(home, "share"),   # system, which refuses a
               XDG_CONFIG_HOME=os.path.join(home, "config"))                                                        # redirected profile
    for k in ("XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
        os.makedirs(env[k], exist_ok=True)
if sys.platform.startswith("linux"):                     # the hand-off to the browser is recorded, not performed: there is no browser to watch here
    with open(os.path.join(stub, "xdg-open"), "w") as f:
        f.write(f'#!/bin/sh\necho "$1" >> "{opened}"\n')
    os.chmod(os.path.join(stub, "xdg-open"), 0o755)
    env["PATH"] = stub + os.pathsep + env["PATH"]
if sys.platform == "win32" and os.environ.get("WV2_FIXED_OUT"):   # asked for by the windows-arm64 variants only (owner decision 2026-12-29)
    import webview2_fixed_runtime as wfr                  # Microsoft's Fixed Version runtime and its driver, pinned by sha256 and signature
    try:
        fixed = wfr.prepare_from_env(os.environ["WV2_FIXED_OUT"])
    except (wfr.Refused, OSError) as e:                    # fail closed: no window is driven on a runtime that is not the pinned one
        print(f"REFUSED: the Fixed Version WebView2 runtime or its driver: {e}", file=sys.stderr, flush=True)
        sys.exit(2)
    # this process and its children only (tauri-driver, msedgedriver, the launcher): never the job's environment
    os.environ["WEBVIEW2_BROWSER_EXECUTABLE_FOLDER"] = env["WEBVIEW2_BROWSER_EXECUTABLE_FOLDER"] = fixed["folder"]
    os.environ["NATIVE_DRIVER"] = env["NATIVE_DRIVER"] = fixed["driver"]
    webview2_runtime["fixed_version_runtime"] = fixed
    note = (f"WebView2 Fixed Version runtime {fixed['version']} (sha256 {fixed['runtime_sha256']}, signed by {fixed['runtime_signer']}) "
            f"in {fixed['folder']}; msedgedriver {fixed['version']} (sha256 {fixed['driver_sha256']})")
    print(note, flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(note + "\n")
cmd = ["tauri-driver", "--port", "4444"]
if os.environ.get("NATIVE_DRIVER"):
    cmd += ["--native-driver", os.environ["NATIVE_DRIVER"]]
drv_log = open(os.path.join(home, "tauri-driver.log"), "wb")
td = subprocess.Popen(cmd, env=env, stdout=drv_log, stderr=subprocess.STDOUT)
DRIVER_DEADLINE_S = 60.0


def driver_ready():
    """None when the WebDriver answers its status request, else why not. An open port is NOT enough: tauri-driver listens before the
    platform's own driver behind it does, and then drops the session request. /status is passed on to that driver."""
    try:
        with urllib.request.urlopen("http://127.0.0.1:4444/status", timeout=3) as r:
            return None if r.status == 200 else f"HTTP {r.status}"
    except Exception as e:  # noqa: BLE001 - refused, dropped, a gateway error: not ready yet
        return f"{type(e).__name__}: {e}"


_end = time.monotonic() + DRIVER_DEADLINE_S
while True:
    why = driver_ready()
    if why is None:
        break
    if td.poll() is not None or time.monotonic() >= _end:
        drv_log.flush()
        record("the launcher window opens with its controls", "FAIL", f"timed out after {DRIVER_DEADLINE_S:.0f} s waiting for the WebDriver to answer /status "
               f"(tauri-driver exit {td.poll()}; {why}): " + open(drv_log.name, errors="replace").read()[-800:])
        finish()
    time.sleep(0.2)
driver = None


def sidecars():
    """PIDs of running sidecar processes (by name, on a throwaway machine). A tool that cannot be run is an error, never "none"."""
    name = "redevops-sidecar"
    if sys.platform == "win32":
        r = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {name}.exe", "/FO", "CSV", "/NH"], capture_output=True, text=True, check=True)
        return [l for l in r.stdout.splitlines() if name in l]
    r = subprocess.run(["pgrep", "-f", name], capture_output=True, text=True)
    if r.returncode not in (0, 1):                       # 1: no process matches
        raise RuntimeError(f"pgrep exited {r.returncode}: {r.stderr.strip()}")
    return [p for p in r.stdout.split() if p.strip()]


def listening(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def text(i):
    return driver.find_element(By.ID, i).text


def t_window():
    global driver
    o = ArgOptions(); o.set_capability("browserName", "wry"); o.set_capability("tauri:options", {"application": app})
    driver = webdriver.Remote(command_executor="http://127.0.0.1:4444", options=o)
    WebDriverWait(driver, 30).until(lambda d: d.find_element(By.ID, "start"))
    line = text("release-line")
    assert driver.find_element(By.ID, "view-main").is_displayed()
    runtime = ""
    if sys.platform == "win32":                           # the runtime the web view really loaded, from its browser process's image
        import webview2_fixed_runtime as wfr  # noqa: F811
        asked = os.environ.get("WEBVIEW2_BROWSER_EXECUTABLE_FOLDER", "")
        webview2_runtime.update(wfr.loaded_runtime(os.path.basename(app)), asked_folder=asked or "(evergreen)")
        runtime = f"; WebView2 runtime {webview2_runtime.get('version')} from {webview2_runtime.get('path')}"
        print("WebView2 runtime loaded by the launcher window: " + json.dumps(webview2_runtime), flush=True)
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
                f.write(f"WebView2 runtime loaded by the launcher window: {webview2_runtime.get('version')} from {webview2_runtime.get('path')} "
                        f"(asked for: {asked or 'the evergreen runtime'})\n")
        # a gate that asked for the Fixed Version runtime and got another one has not tested what it says
        assert wfr.runs_on_the_asked_runtime(webview2_runtime, asked), f"the web view did not load the runtime asked for in {asked}: {webview2_runtime}"
    return f'release line "{line}"; buttons: ' + ", ".join(b.text for b in driver.find_elements(By.CSS_SELECTOR, "#view-main button") if b.is_displayed()) + runtime


def _ps(script, timeout=60):
    """A PowerShell answer for the evidence (bounded; never raises: what could not be read is said)."""
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True, timeout=timeout)
        return (r.stdout + r.stderr).strip()
    except Exception as e:  # noqa: BLE001
        return f"(could not run: {type(e).__name__}: {e})"


def _pe_machine(path):
    try:
        with open(path, "rb") as f:
            f.seek(0x3C); f.seek(int.from_bytes(f.read(4), "little"))
            if f.read(4) != b"PE\0\0":
                return "not PE"
            return {0x8664: "x64", 0xAA64: "arm64", 0x14C: "x86"}.get(int.from_bytes(f.read(2), "little"), "other")
    except OSError as e:
        return f"unreadable ({e.__class__.__name__})"


PROCS = ("Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^(agentic-r0prime|redevops-sidecar|msedgewebview2|msedgedriver|tauri-driver)' } | "
         "Select-Object ProcessId, ParentProcessId, Name, ExecutablePath, CommandLine | Format-List | Out-String -Width 400")


def windows_session_diagnosis():
    """Why no WebDriver session could be made on Windows: evidence only, the check stays FAIL. (Rehearsal 52288729574, windows-11-arm:
    "session not created: DevToolsActivePort file doesn't exist", which says only that no web view with remote debugging appeared.)"""
    d = {"launcher": app, "launcher_pe": _pe_machine(app), "python": platform.machine(), "native_driver": os.environ.get("NATIVE_DRIVER", ""),
         "native_driver_pe": _pe_machine(os.environ.get("NATIVE_DRIVER", "")) if os.environ.get("NATIVE_DRIVER") else "",
         "processes_after_the_failed_session": _ps(PROCS)[-3000:]}
    # a launcher that finds another copy running asks it to show its window and exits at once (credentials_key::instance_lock): the
    # driver then never sees a web view. Its lock is launcher.lock in the app's data folder.
    d["launcher_locks"] = _ps("Get-ChildItem -Path $env:APPDATA, $env:LOCALAPPDATA -Filter launcher.lock -Recurse -ErrorAction SilentlyContinue -Depth 3 | "
                              "ForEach-Object { $_.FullName + ' ' + $_.LastWriteTime.ToString('o') }")
    d["webview2_runtime"] = _ps("Get-ItemProperty 'HKLM:\\SOFTWARE\\WOW6432Node\\Microsoft\\EdgeUpdate\\Clients\\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}', "
                                "'HKLM:\\SOFTWARE\\Microsoft\\EdgeUpdate\\Clients\\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}' -ErrorAction SilentlyContinue | "
                                "Select-Object pv, location | Format-List | Out-String")
    # 1. the native driver alone, verbose, with the capabilities tauri-driver gives it (browserName webview2, ms:edgeOptions binary)
    nd = os.environ.get("NATIVE_DRIVER")
    if nd:
        log = os.path.join(home, "msedgedriver-verbose.log")
        port = 4446
        p = subprocess.Popen([nd, f"--port={port}", "--verbose", f"--log-path={log}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            end = time.monotonic() + 30
            while time.monotonic() < end and not listening(port):
                time.sleep(0.3)
            body = json.dumps({"capabilities": {"alwaysMatch": {"browserName": "webview2", "ms:edgeOptions": {"binary": app, "args": [], "webviewOptions": {}}}}}).encode()
            req = urllib.request.Request(f"http://127.0.0.1:{port}/session", data=body, headers={"content-type": "application/json"}, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    made = json.loads(r.read() or b"{}")
                d["native_driver_alone"] = "a session WAS made: " + json.dumps(made)[:300]
                sid = (made.get("value") or {}).get("sessionId")
                if sid:
                    try:
                        urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/session/{sid}", method="DELETE"), timeout=30).read()
                    except Exception:  # noqa: BLE001
                        pass
            except urllib.error.HTTPError as e:
                d["native_driver_alone"] = f"HTTP {e.code}: " + (e.read() or b"").decode(errors="replace")[:600]
            except Exception as e:  # noqa: BLE001
                d["native_driver_alone"] = f"{type(e).__name__}: {e}"
        finally:
            p.kill()
            try:
                p.wait(timeout=10)
            except Exception:  # noqa: BLE001
                pass
        try:
            text_ = open(log, errors="replace").read()
            keep = [l for l in text_.splitlines() if re.search(r"(?i)launch|command line|binary|webview|devtools|user-data|exit|error|crash|WEBVIEW2", l)]
            d["msedgedriver_verbose"] = "\n".join(keep[-60:])[-5000:]
        except OSError as e:
            d["msedgedriver_verbose"] = f"(no log: {e.__class__.__name__})"
        d["processes_after_the_native_driver"] = _ps(PROCS)[-3000:]
    # 2. the launcher alone, asked for remote debugging the way the driver asks the web view, with its stdout and stderr kept
    dbg, udf = 9333, os.path.join(home, "webview2-data")
    os.makedirs(udf, exist_ok=True)
    env2 = dict(env, WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=f"--remote-debugging-port={dbg}", WEBVIEW2_USER_DATA_FOLDER=udf)
    out_path = os.path.join(home, "launcher-alone.log")
    with open(out_path, "wb") as lo:
        lp = subprocess.Popen([app], env=env2, stdout=lo, stderr=subprocess.STDOUT)
    seen, end = None, time.monotonic() + 60
    while time.monotonic() < end:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{dbg}/json/version", timeout=3) as r:
                seen = r.read().decode(errors="replace")[:300]
                break
        except Exception:  # noqa: BLE001
            if lp.poll() is not None:
                break
            time.sleep(1)
    d["launcher_alone"] = {"exit_code_within_60s": lp.poll(), "devtools_answered": seen,
                           "output": open(out_path, errors="replace").read()[-1500:],
                           "processes": _ps(PROCS)[-3000:],
                           "devtools_files": sorted(str(q) for q in __import__("pathlib").Path(udf).rglob("DevToolsActivePort"))}
    if lp.poll() is None:
        subprocess.run(["taskkill", "/PID", str(lp.pid), "/T", "/F"], capture_output=True, timeout=60)
    d["application_event_log"] = _ps("Get-WinEvent -FilterHashtable @{LogName='Application'; Level=1,2,3; StartTime=(Get-Date).AddMinutes(-15)} -MaxEvents 20 "
                                     "-ErrorAction SilentlyContinue | Where-Object { $_.Message -match 'agentic|webview|edge|r0prime' } | "
                                     "Format-List TimeCreated, ProviderName, Id, Message | Out-String -Width 400")[-4000:]
    return d


check("the launcher window opens with its controls", t_window)
if driver is None:
    try:
        drv_log.flush(); print(open(drv_log.name, errors="replace").read()[-1500:])
    except Exception:  # noqa: BLE001
        pass
    if sys.platform == "win32":                           # evidence of why, kept in the result; the check stays FAIL
        try:
            diagnosis = windows_session_diagnosis()
        except Exception as e:  # noqa: BLE001
            diagnosis = {"error": f"{type(e).__name__}: {e}"}
        print("DIAGNOSIS (why no WebDriver session):\n" + json.dumps(diagnosis, indent=1), flush=True)
        for r_ in results:
            if r_["name"] == "the launcher window opens with its controls" and r_["status"] == "FAIL":
                r_["diagnosis"] = diagnosis
    td.kill(); finish()
state = {}


def t_check():
    driver.find_element(By.ID, "check").click()
    WebDriverWait(driver, 120).until(lambda d: text("out") and "Working" not in text("out"))
    t = text("out")
    # The report states "verified" or "not verified" with each check's reason. A device that is not verified is an answer, not a failure: the
    # report exits 0 and the window must not show it under "Error:", and no check it did not run may read "deny" (NEW-B5-1, SNAP-m2).
    assert not t.startswith("Error"), t[:300].replace("\n", " / ")
    m = re.search(r"device\s*:\s*(verified|not verified)\b", t)
    assert "device readiness" in t and m, t[:300].replace("\n", " / ")
    assert not re.search(r"^\s+\w+\s+deny\s*$", t, re.M), t[:300].replace("\n", " / ")
    assert re.search(r"^\s+containers\s+(verified|not verified|not checked|not found):", t, re.M), t[:300].replace("\n", " / ")
    return f"verdict {m.group(1)}"


def t_start():
    assert not sidecars(), "a sidecar was already running before Start"
    driver.find_element(By.ID, "start").click()
    WebDriverWait(driver, 180).until(lambda d: "Running at" in text("out") or text("out").startswith("Error"))
    t = text("out"); assert "Running at" in t, t[:300].replace("\n", " / ")
    m = re.search(r"Running at (http://127\.0\.0\.1:(\d+))", t); assert m, t[:200]
    state["origin"], state["port"] = m.group(1), int(m.group(2))
    assert listening(state["port"]), "nothing listens on the port the window names"
    assert sidecars(), "the control plane runs but no sidecar process is found: the later 'no sidecar is left' checks could not fail"
    return t.replace("\n", " ")[:120]


def t_serves():
    with urllib.request.urlopen(state["origin"] + "/", timeout=15) as r:
        assert r.status == 200 and b"<html" in r.read(4096).lower()
    try:
        urllib.request.urlopen(state["origin"] + "/api/projects", timeout=15); raise AssertionError("the API answered without a session")
    except urllib.error.HTTPError as e:
        assert e.code == 401, e.code
    return "UI 200; API 401 without the session"


def t_handoff():
    for _ in range(20):
        if os.path.exists(opened):
            break
        time.sleep(0.5)
    target = open(opened).read().strip().splitlines()[-1]
    assert target, "nothing was handed to the browser"
    if sys.platform.startswith("linux"):                 # SNAP-B1: the loopback URL itself (a confined browser cannot read a local file)
        # docs/LOCAL_API_SECURITY.md 4.3: the URL carries only a sign-in transaction id (not a credential), never a launch code
        assert re.fullmatch(r"http://127\.0\.0\.1:\d+(/[A-Za-z0-9._~/-]*)?/#tx=[A-Za-z0-9_-]{16,64}", target), "not a launch URL: " + target[:30]
        WebDriverWait(driver, 30).until(lambda d: "opened in your browser" in text("out"))   # the stub opener exited 0
    else:
        assert target.startswith(("file:", "/")) and "#" not in target, "the opener got more than the redirect file's path: " + target[:80]
    return "handed to the browser: " + re.sub(r"[A-Za-z0-9_-]{20,}", "…", target)[:120]


def t_start_twice():
    before = sidecars()
    driver.find_element(By.ID, "start").click()
    WebDriverWait(driver, 120).until(lambda d: "Running at" in text("out") or text("out").startswith("Error"))
    assert "Running at" in text("out"), text("out")[:200]
    after = sidecars()
    assert len(after) <= max(len(before), 2), f"a second Start left more processes: {len(before)} -> {len(after)}"
    return f"still one control plane ({len(after)} process entries)"


def t_about():
    driver.find_element(By.ID, "open-about").click()
    WebDriverWait(driver, 30).until(lambda d: d.find_element(By.ID, "view-about").is_displayed() and len(text("about-body")) > 100)
    body = text("about-body"); title = text("about-title")
    driver.find_element(By.ID, "about-back").click()
    WebDriverWait(driver, 10).until(lambda d: d.find_element(By.ID, "view-main").is_displayed())
    assert re.search(r"licen[cs]e|notice|version", body, re.I), body[:200]
    return f'"{title}": {len(body)} characters, back to the main view'


def t_stop():
    driver.find_element(By.ID, "stop").click()
    WebDriverWait(driver, 60).until(lambda d: "Working" not in text("out"))
    for _ in range(40):
        if not listening(state["port"]) and not sidecars():
            break
        time.sleep(0.5)
    assert not listening(state["port"]), "the port is still open after Stop"
    assert not sidecars(), "a sidecar process is still running after Stop"
    return text("out").replace("\n", " ")[:100]


def launcher_pids():
    """PIDs of running launcher processes (by executable name, on a throwaway machine)."""
    if sys.platform == "win32":
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq agentic-r0prime.exe", "/FO", "CSV", "/NH"], capture_output=True, text=True, check=True)
        return [int(l.split('","')[1]) for l in r.stdout.splitlines() if l.lower().startswith('"agentic-r0prime.exe"')]
    r = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True, text=True, check=True)
    rows = [l.split(None, 1) for l in r.stdout.splitlines()]
    return [int(row[0]) for row in rows if len(row) == 2 and os.path.basename(row[1].split()[0]) == "agentic-r0prime"]


def stopped_within(port, seconds):
    end = time.monotonic() + seconds
    while True:
        if not listening(port) and not sidecars():
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.5)


def related_processes():
    """For a failure message: is it the launcher that still runs (the driver did not end the app it started), or only its service?"""
    if sys.platform == "win32":
        r = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True)
        return "; ".join(l.split('","')[0].strip('"') + " " + l.split('","')[1] for l in r.stdout.splitlines() if re.search(r"agentic|redevops", l, re.I))[:500]
    r = subprocess.run(["ps", "-eo", "pid=,ppid=,args="], capture_output=True, text=True)
    return "; ".join(" ".join(l.split())[:140] for l in r.stdout.splitlines() if re.search(r"agentic-r0prime|redevops-sidecar|AppRun|AppImage", l))[:500]


def t_quit_cleans_up():
    driver.find_element(By.ID, "start").click()
    WebDriverWait(driver, 180).until(lambda d: "Running at" in text("out") or text("out").startswith("Error"))
    port = int(re.search(r"127\.0\.0\.1:(\d+)", text("out")).group(1)); assert listening(port)
    state["quit_port"] = port
    assert launcher_pids(), "the running launcher is not found by name: whether the driver ended it could not be told"
    driver.quit()
    stopped = stopped_within(port, 30)
    if str(app).lower().endswith(".appimage"):
        # The driver ends the wrapper it started, whatever happens below it, so on an AppImage this step has never closed the launcher window, and a stopped control plane
        # here would only be a side effect of the wrapper going. It is recorded UNSUPPORTED whatever was observed. That the control plane stops with the launcher process is
        # a separate check under its own name (t_tether); a person closes the window on both architectures before general availability (packaging/acceptance/appimage-window-close.md).
        raise NotTested("AppImage: the test driver cannot close the launcher window, so the window close is not tested here (a person must). Observed after the driver ended its session: "
                        + ("the control plane stopped" if stopped else "the control plane was still running") + "; launcher process "
                        + ("still running" if launcher_pids() else "ended") + " | " + related_processes())
    if stopped:
        return "ending the session ended the application and its control plane"
    if launcher_pids():
        # seen on the AppImage run from its self-extracting file: the driver ends the wrapper it started, not the application below it.
        # An application that still runs rightly keeps its control plane, so nothing about closing it has been tested.
        raise NotTested("the driver ended its session and the launcher itself is still running: the application was never closed | " + related_processes())
    raise AssertionError("the control plane outlived the launcher window | still running: " + related_processes())


def t_tether():
    port = state["quit_port"]
    left = launcher_pids()
    for pid in left:                                     # the application this run started, by pid
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
        else:
            os.kill(pid, 15)
    assert stopped_within(port, 60), "the control plane outlived its launcher process | still running: " + related_processes()
    assert not launcher_pids(), "the launcher did not end"
    return ("ended the launcher process(es) the driver had left: " if left else "the driver had already ended the launcher process: ") + "the port closed and no sidecar is left"


check('"Check this device" runs the readiness report in the window', t_check)
check('"Start & open" starts the control plane and names its address', t_start)
if "port" in state:
    check("the control plane the window started serves the UI and refuses a caller without the session", t_serves)
    if sys.platform.startswith("linux"):
        check("the browser hand-off happens, and the one-time code is not put on a command line", t_handoff)
    else:                                                # it used to be recorded as PASS here without looking at anything
        record("the browser hand-off happens, and the one-time code is not put on a command line", "UNSUPPORTED",
               "the hand-off is performed by the operating system here and is not intercepted: nothing about it was checked")
    check("pressing Start again does not start a second control plane", t_start_twice)
    check('"About / Legal" opens with the licence texts and returns', t_about)
    check('"Stop" stops it: the port closes and no sidecar is left', t_stop)
    check("ending the WebDriver session that holds the window stops the running control plane (not a person closing the window)", t_quit_cleans_up)
    if "quit_port" in state:
        check("when the launcher process ends, the control plane it started stops", t_tether)
try:
    driver.quit()
except Exception:  # noqa: BLE001
    pass
td.terminate()
finish()
