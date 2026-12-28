"""Can this process reach a container runtime's engine? One cheap, read-only question to the engine itself.

A ``docker`` or ``podman`` command on PATH says nothing about whether containers can run: the strict snap bundles the ``docker`` command and
cannot reach the host's engine until its docker interface is connected, a Linux user outside the ``docker`` group gets "permission denied", and
an engine that is not started answers nobody. So the answer here comes from the engine: ``GET /_ping`` on its local socket, with a short timeout.

The result is one of:

    available       the engine answered HTTP 200 on its socket (verified)
    not_reachable   a socket exists or a runtime is installed, and the engine could not be reached; ``code`` says why
                    (permission_denied, snap_interface_not_connected, not_running, no_answer)
    not_checked     a runtime may be there, but this check cannot ask it (a Windows named pipe, a remote DOCKER_HOST)
    not_found       no runtime command and no engine socket

Nothing here runs a command, needs a privilege or changes anything: it opens a Unix socket, writes one request and reads the status line. The
remedies it words (connect the snap's docker interface, start Docker, join the docker group) are for the person to run; the app never runs them.
"""
from __future__ import annotations

import errno
import os
import shutil
import socket
import stat
import sys
import time
from dataclasses import dataclass, replace
from typing import Callable, Dict, List, Mapping, Optional, Tuple

AVAILABLE = "available"
NOT_REACHABLE = "not_reachable"
NOT_CHECKED = "not_checked"
NOT_FOUND = "not_found"

PERMISSION_DENIED = "permission_denied"
SNAP_INTERFACE = "snap_interface_not_connected"
NOT_RUNNING = "not_running"
NO_ANSWER = "no_answer"

#: The snap's plug for the Docker engine socket (snap/snapcraft.yaml, apps.railsapps.plugs).
SNAP_DOCKER_PLUG = "docker"
#: How long the engine has to answer, in seconds. The check runs when a person presses "Check this device".
TIMEOUT = 1.0

_NAMES = {"docker": "Docker", "podman": "Podman"}


@dataclass(frozen=True)
class RuntimeCheck:
    state: str
    #: "docker" | "podman" | "" (none).
    runtime: str = ""
    #: Why it is not reachable (one of the codes above), "" otherwise.
    code: str = ""
    #: The socket asked (or the one expected), "" when none.
    endpoint: str = ""
    #: What was found, in one plain sentence.
    words: str = ""
    #: What the person can do about it, in one plain sentence; "" when nothing is needed.
    remedy: str = ""

    @property
    def verified(self) -> bool:
        return self.state == AVAILABLE


# ── the probe of one socket ──────────────────────────────────────────────────────────────────────────────────────────

#: (outcome, detail): outcome is "ok", "missing", "denied", "refused", "no_answer" or "unsupported" (this system cannot open a Unix socket);
#: detail is the HTTP status or the error.
Ping = Tuple[str, str]


def ping_socket(path: str, timeout: float = TIMEOUT) -> Ping:
    """``GET /_ping`` over the Unix socket at ``path``: the engine API's cheapest read (no version, no data). Never raises. ``timeout`` bounds
    the whole exchange (connect, request and status line), not each call."""
    if not hasattr(socket, "AF_UNIX"):
        return "unsupported", "this system has no Unix sockets"
    deadline = time.monotonic() + timeout

    def left() -> float:
        rest = deadline - time.monotonic()
        if rest <= 0:
            raise socket.timeout("deadline")
        return rest
    s = None
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(left())
        s.connect(path)
        s.settimeout(left())
        s.sendall(b"GET /_ping HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        data = b""
        while b"\r\n" not in data and len(data) < 1024:
            s.settimeout(left())
            chunk = s.recv(1024)
            if not chunk:
                break
            data += chunk
    except socket.timeout:
        return "no_answer", f"no answer within {timeout:g} s"
    except OSError as e:
        if e.errno in (errno.ENOENT, errno.ENOTDIR):
            return "missing", e.strerror or "no such socket"
        if e.errno in (errno.EACCES, errno.EPERM):
            return "denied", e.strerror or "permission denied"
        if e.errno in (errno.ECONNREFUSED, errno.ENOTSOCK):
            return "refused", e.strerror or "connection refused"
        return "no_answer", e.strerror or type(e).__name__
    finally:
        if s is not None:
            s.close()
    parts = data.split(b"\r\n", 1)[0].split()
    if len(parts) >= 2 and parts[0].startswith(b"HTTP/") and parts[1] == b"200":
        return "ok", "200"
    return "no_answer", ("HTTP " + parts[1].decode("ascii", "replace")) if len(parts) >= 2 else "an answer that is not HTTP"


def _write_allowed(st: os.stat_result) -> bool:
    """Whether the file permissions (owner, group, mode) let this user connect to the socket: a Unix socket needs write permission."""
    if not hasattr(os, "geteuid"):
        return False
    uid = os.geteuid()
    if uid == 0:
        return True
    if st.st_uid == uid:
        return bool(st.st_mode & stat.S_IWUSR)
    if st.st_gid == os.getegid() or st.st_gid in os.getgroups():
        return bool(st.st_mode & stat.S_IWGRP)
    return bool(st.st_mode & stat.S_IWOTH)


# ── where to look ────────────────────────────────────────────────────────────────────────────────────────────────────

def candidate_sockets(platform: str, env: Mapping[str, str], home: str) -> Optional[List[Tuple[str, str]]]:
    """(runtime, socket path) to ask, most usual first. None when the engine is named somewhere this check cannot ask (DOCKER_HOST over TCP,
    SSH or a named pipe)."""
    host = env.get("DOCKER_HOST", "").strip()
    out: List[Tuple[str, str]] = []
    if host:
        if not host.startswith("unix://"):
            return None
        out.append(("docker", host[len("unix://"):]))
    if platform.startswith("linux"):
        run = env.get("XDG_RUNTIME_DIR") or (f"/run/user/{os.geteuid()}" if hasattr(os, "geteuid") else "/run/user/0")
        out += [("docker", "/var/run/docker.sock"), ("docker", f"{run}/docker.sock"),
                ("podman", f"{run}/podman/podman.sock"), ("podman", "/run/podman/podman.sock")]
    elif platform.startswith("darwin"):
        out += [("docker", f"{home}/.docker/run/docker.sock"), ("docker", "/var/run/docker.sock"),
                ("docker", f"{home}/.colima/default/docker.sock"), ("docker", f"{home}/.orbstack/run/docker.sock"),
                ("docker", f"{home}/.rd/docker.sock")]
    seen, unique = set(), []
    for rt, p in out:
        if p not in seen:
            seen.add(p)
            unique.append((rt, p))
    return unique


# ── the words ────────────────────────────────────────────────────────────────────────────────────────────────────────

def _snap_connect(snap: str) -> str:
    return f"sudo snap connect {snap}:{SNAP_DOCKER_PLUG}"


def _start(rt: str, platform: str) -> str:
    if rt == "podman":
        return ("Start Podman's socket: systemctl --user enable --now podman.socket" if platform.startswith("linux")
                else "Start Podman (podman machine start).")
    return "Start Docker Desktop." if platform.startswith("darwin") else "Start Docker: sudo systemctl start docker"


def _denied(rt: str, path: str, platform: str, snap: str, dac_ok: Optional[bool]) -> RuntimeCheck:
    name = _NAMES[rt]
    if snap and dac_ok:
        # The file permissions let this user in, so the refusal is the snap's confinement: its docker interface is not connected.
        return RuntimeCheck(NOT_REACHABLE, rt, SNAP_INTERFACE, path,
                            f"This snap is not allowed to reach {name}: its {SNAP_DOCKER_PLUG} interface is not connected.",
                            f"Connect the snap's {SNAP_DOCKER_PLUG} interface: {_snap_connect(snap)}")
    if platform.startswith("linux") and rt == "docker":
        remedy = "Add your user to the docker group (sudo usermod -aG docker $USER), then sign out and back in."
        if snap:
            remedy += f" The snap also needs its {SNAP_DOCKER_PLUG} interface connected, if it is not yet: {_snap_connect(snap)}"
    elif rt == "podman":
        remedy = "Use Podman's socket for your own user: systemctl --user enable --now podman.socket"
    else:
        remedy = "Start Docker Desktop under your own user account."
    return RuntimeCheck(NOT_REACHABLE, rt, PERMISSION_DENIED, path,
                        f"Your user account is not allowed to use {name}'s socket ({path}).", remedy)


def check(*, platform: Optional[str] = None, env: Optional[Mapping[str, str]] = None, home: Optional[str] = None,
          snap: Optional[str] = None, which: Callable[[str], Optional[str]] = shutil.which,
          ping: Callable[[str], Ping] = ping_socket, stat_of: Callable[[str], os.stat_result] = os.stat) -> RuntimeCheck:
    """Ask the container engine whether it answers. Every argument is a seam for tests; the defaults are the real host. The words show a
    socket in the home folder as ``~/...`` (the report is shown and copied; ``endpoint`` keeps the full path)."""
    platform = sys.platform if platform is None else platform
    env = os.environ if env is None else env
    home = os.path.expanduser("~") if home is None else home
    if snap is None:
        from agentic_os.desktop_credentials import snap_name   # noqa: PLC0415 - the one kernel-asked answer every caller uses
        snap = snap_name()
    r = _check(platform, env, home, snap, which, ping, stat_of)
    h = home.rstrip("/")
    if len(h) > 1 and r.words:
        r = replace(r, words=r.words.replace(h + "/", "~/"))
    return r


def _check(platform: str, env: Mapping[str, str], home: str, snap: str, which: Callable[[str], Optional[str]],
           ping: Callable[[str], Ping], stat_of: Callable[[str], os.stat_result]) -> RuntimeCheck:
    clis = [rt for rt in ("docker", "podman") if which(rt)]
    installed = clis[0] if clis else ""

    cands = candidate_sockets(platform, env, home)
    if cands is None:
        return RuntimeCheck(NOT_CHECKED, installed or "docker", "", env.get("DOCKER_HOST", ""),
                            "DOCKER_HOST names an engine this check cannot ask (it asks only a local socket).",
                            "")
    if not cands:
        if not installed:
            return RuntimeCheck(NOT_FOUND, words="No container runtime (Docker or Podman) was found.")
        return RuntimeCheck(NOT_CHECKED, installed, "", "",
                            f"{_NAMES[installed]} is installed. This check cannot yet ask its engine on this system whether it is running.",
                            "")

    tried: Dict[str, Tuple[str, str, str]] = {}          # path -> (runtime, outcome, detail)
    for rt, path in cands:
        outcome, detail = ping(path)
        if outcome == "ok":
            return RuntimeCheck(AVAILABLE, rt, "", path, f"{_NAMES[rt]} answered at {path}.")
        if outcome == "unsupported":
            return RuntimeCheck(NOT_CHECKED, installed or rt, "", path,
                                f"This check cannot open the engine's socket on this system ({detail}).", "")
        tried[path] = (rt, outcome, detail)

    # Nothing answered: report the most telling failure (a socket that refused us says more than one that is not there). An engine this
    # check never asked (another runtime, another docker context) comes before "not running": the one in use may be that one.
    for want in ("denied", "elsewhere", "refused", "no_answer"):
        if want == "elsewhere":
            other = None if snap else _elsewhere(cands, clis, home)
            if other is not None:
                return other
            continue
        for path, (rt, outcome, detail) in tried.items():
            if outcome != want:
                continue
            name = _NAMES[rt]
            if want == "denied":
                try:
                    dac_ok: Optional[bool] = _write_allowed(stat_of(path))
                except OSError:
                    dac_ok = None
                return _denied(rt, path, platform, snap, dac_ok)
            if want == "refused":
                return RuntimeCheck(NOT_REACHABLE, rt, NOT_RUNNING, path,
                                    f"{name} is not running: nothing answers at {path}.", _start(rt, platform))
            return RuntimeCheck(NOT_REACHABLE, rt, NO_ANSWER, path,
                                f"{name}'s engine did not answer at {path} ({detail}).", f"Restart {name}.")

    # No socket anywhere.
    first = cands[0][1]
    if snap:
        return RuntimeCheck(NOT_REACHABLE, "docker", NOT_RUNNING, first,
                            f"Docker is not installed or not running on this computer: there is no socket at {first}.",
                            f"Install and start Docker, then connect the snap's {SNAP_DOCKER_PLUG} interface: {_snap_connect(snap)}")
    if not installed:
        return RuntimeCheck(NOT_FOUND, words="No container runtime (Docker or Podman) was found.")
    path = next(p for rt, p in cands if rt == installed)        # _elsewhere() above found every installed runtime among those asked
    return RuntimeCheck(NOT_REACHABLE, installed, NOT_RUNNING, path,
                        f"The {installed} command is installed, but no engine answers where it usually listens (there is no socket at "
                        f"{path}): it is not running, or it listens somewhere this check does not look.",
                        _start(installed, platform))


def _elsewhere(cands: List[Tuple[str, str]], clis: List[str], home: str) -> Optional[RuntimeCheck]:
    """NOT_CHECKED when an installed runtime keeps its engine somewhere this check does not look: a runtime with no socket asked here
    (Podman's machine on macOS), or a docker context other than the usual ones. None otherwise."""
    asked = {rt for rt, _ in cands}
    unasked = [rt for rt in clis if rt not in asked]
    if unasked:
        return RuntimeCheck(NOT_CHECKED, unasked[0], "", "",
                            f"{_NAMES[unasked[0]]} is installed. This check does not know where its engine listens on this system, so it "
                            "did not ask it.", "")
    context = _docker_context(home) if "docker" in clis else ""
    if context:
        return RuntimeCheck(NOT_CHECKED, "docker", "", "",
                            f"The docker command uses the context \"{context}\", whose engine this check does not ask.", "")
    return None


#: Docker contexts whose engine is one of the sockets asked above.
_USUAL_CONTEXTS = ("", "default", "desktop-linux", "colima", "orbstack", "rancher-desktop", "rootless")


def _docker_context(home: str) -> str:
    """The docker command's current context when it is one whose engine this check does not ask (~/.docker/config.json), else ""."""
    import json  # noqa: PLC0415
    try:
        with open(os.path.join(home, ".docker", "config.json"), encoding="utf-8") as f:
            name = json.load(f).get("currentContext", "")
    except (OSError, ValueError, AttributeError):
        return ""
    name = name if isinstance(name, str) else ""
    return "" if name in _USUAL_CONTEXTS else name[:64]


def describe(result: RuntimeCheck) -> str:
    """One line for the device report: the state word, what was found and, when something can be done, what."""
    head = {AVAILABLE: "verified", NOT_REACHABLE: "not verified", NOT_CHECKED: "not checked", NOT_FOUND: "not found"}[result.state]
    text = f"{head}: {result.words}"
    if result.remedy:
        text += f" {result.remedy}"
    return text


__all__ = ["AVAILABLE", "NOT_REACHABLE", "NOT_CHECKED", "NOT_FOUND", "PERMISSION_DENIED", "SNAP_INTERFACE", "NOT_RUNNING", "NO_ANSWER",
           "RuntimeCheck", "check", "describe", "ping_socket", "candidate_sockets", "SNAP_DOCKER_PLUG", "TIMEOUT"]
