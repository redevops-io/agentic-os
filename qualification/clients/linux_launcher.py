"""Standalone Linux AT-SPI package check. Only for a disposable offline desktop.

Start the verified launcher inside the same private D-Bus and Xvfb session first.
Pass the launcher's PID, never a user-provided command, URL or action.
"""
import json
import os
from pathlib import Path
import subprocess
import socket
import sys
import time
import urllib.error
import urllib.request

import pyatspi


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(pid):
    require({name for _, name in socket.if_nameindex()} == {"lo"}, "offline network namespace required")
    require(os.getuid() != 0 and os.environ.get("DISPLAY", "").startswith(":"), "local test session required")
    proc = Path("/proc") / str(pid)
    start = (proc / "stat").read_text().rsplit(")", 1)[1].split()[19]

    def identity():
        require((proc / "exe").samefile("/usr/bin/agentic-r0prime") and proc.owner() == Path.home().owner()
                and (proc / "stat").read_text().rsplit(")", 1)[1].split()[19] == start, "launcher changed")

    def observe():
        identity()
        targets = [app for app in pyatspi.Registry.getDesktop(0)
                   if app.name == "agentic-r0prime" and app.get_process_id() == pid]
        require(len(targets) == 1, "no unique target process")
        frames = [w for w in targets[0] if w.getRoleName() == "frame" and w.name == "Agentic Apps R0-prime"]
        require(len(frames) == 1, "no unique target window")
        return frames[0]

    frame = observe()

    def button_for(name):
        current = observe()
        require(current == frame, "window replaced")
        stack, found = [current], []
        for _ in range(256):
            if not stack:
                break
            element = stack.pop()
            if element.getRoleName() == "push button" and element.name == name:
                found.append(element)
            stack.extend(child for child in element if child)
        require(not stack and len(found) == 1, "missing or ambiguous action")
        button = found[0]
        renderer = Path("/proc") / str(button.get_process_id())
        stat = (renderer / "stat").read_text().rsplit(")", 1)[1].split()
        require(int(stat[1]) == pid and (renderer / "exe").resolve().name == "WebKitWebProcess"
                and renderer.owner() == proc.owner(), "unexpected renderer")
        return button, renderer, stat[19]

    original = {name: button_for(name) for name in ("Start & open", "Stop")}

    def press(name):
        observed = button_for(name)
        require(observed == original[name], "stale desktop target")
        button = observed[0]
        require(button.getState().contains(pyatspi.STATE_ENABLED), "action unavailable")
        identity()
        require(button.queryAction().doAction(0), "desktop action failed")

    def agent(*args):
        result = subprocess.run(["/usr/bin/redevops-sidecar", "agent", *args], capture_output=True, timeout=20)
        require(result.returncode == 0, "packaged agent command failed")
        return json.loads(result.stdout)

    def wait_for(expected):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            identity()
            if agent("status").get("running") is expected:
                return
            time.sleep(0.5)
        raise TimeoutError("gateway state did not change")

    require(agent("status").get("running") is False, "test needs an idle gateway")
    press("Start & open")
    try:
        wait_for(True)
        link = agent("connect", "--name", "Package check", "--grants", "projects.read")
        try:
            url = link["gateway"]["url"]
            require(url.startswith("http://127.0.0.1:") and url[17:].isdigit(), "unexpected gateway")
            secret = Path(link["token_file"]).read_text().strip()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)

            def invoke(name):
                request = urllib.request.Request(url + "/api/agent-gateway/capabilities/" + name + "/invoke",
                                                 data=b"{}", headers={"Content-Type": "application/json",
                                                                      "Authorization": "Bearer " + secret})
                try:
                    with opener.open(request, timeout=10) as response:
                        return json.load(response)["status"]
                except urllib.error.HTTPError as exc:
                    return exc.code

            require(invoke("projects.list") == "ok", "read unavailable")
            require(invoke("missions.list") in ("denied", "refused", "forbidden", 401, 403), "scope not enforced")
        finally:
            require(agent("disconnect", link["agent"]["id"])["disconnected"], "disconnect failed")
        require(invoke("projects.list") in (401, 403), "revoked grant admitted")
    finally:
        press("Stop")
        wait_for(False)
    print("Package start, scoped read, refusal, revocation and stop passed")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


if __name__ == "__main__":
    run(int(sys.argv[1]))
