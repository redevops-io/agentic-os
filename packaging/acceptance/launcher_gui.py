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
    json.dump({"platform": platform.platform(), "machine": platform.machine(), "launcher": app, "summary": s, "results": results}, open(out, "w"), indent=1)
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
    return f'release line "{line}"; buttons: ' + ", ".join(b.text for b in driver.find_elements(By.CSS_SELECTOR, "#view-main button") if b.is_displayed())


check("the launcher window opens with its controls", t_window)
if driver is None:
    try:
        drv_log.flush(); print(open(drv_log.name, errors="replace").read()[-1500:])
    except Exception:  # noqa: BLE001
        pass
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
