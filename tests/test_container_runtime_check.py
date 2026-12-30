"""Container readiness comes from the engine, not from a command on PATH (SNAP-m2, NEW-B5-1).

"Check this device" said "device : verified" and "local_container allow" in the strict snap while its docker interface was not connected:
only the bundled docker command was on PATH, and the engine's socket refused it. On macOS it opened with "Error: exit exit status: 1" and a
"deny" row for every class, for checks it never ran. Here each outcome of the engine check is faked at the socket, the real socket probe runs
against real Unix sockets, the snap detection runs against the real denied-label case, and the report is read for what it claims.
"""
from __future__ import annotations

import errno
import io
import os
import re
import socket
import stat
import sys
import tempfile
import threading
from pathlib import Path

import pytest

from agentic_os import desktop_credentials as dc
from agentic_os.mission import bootstrap as boot
from agentic_os.mission import container_runtime as cr
from agentic_os.mission import device_posture as dp

ROOT = Path(__file__).resolve().parents[1]
LINUX_ENV = {"XDG_RUNTIME_DIR": "/run/user/1000"}


def _fake_stat(uid=0, gid=111, mode=0o660):
    return lambda path: os.stat_result((stat.S_IFSOCK | mode, 0, 0, 1, uid, gid, 0, 0, 0, 0))


def _check(pings, *, platform="linux", snap="", clis=("docker",), env=None, stat_of=None):
    """``pings``: path -> (outcome, detail); a path not named is missing."""
    return cr.check(platform=platform, env=LINUX_ENV if env is None else env, home="/home/u", snap=snap,
                    which=lambda n: f"/usr/bin/{n}" if n in clis else None,
                    ping=lambda p: pings.get(p, ("missing", "No such file or directory")),
                    stat_of=stat_of or _fake_stat())


# ── each outcome, faked at the socket ──────────────────────────────────────────────────────────────────────────────

def test_an_engine_that_answers_is_the_only_verified_state():
    r = _check({"/var/run/docker.sock": ("ok", "200")})
    assert (r.state, r.runtime, r.endpoint, r.verified) == (cr.AVAILABLE, "docker", "/var/run/docker.sock", True)
    assert cr.describe(r) == "verified: Docker answered at /var/run/docker.sock."


def test_a_rootless_podman_socket_counts_when_it_answers():
    r = _check({"/run/user/1000/podman/podman.sock": ("ok", "200")}, clis=("podman",))
    assert r.verified and r.runtime == "podman"


def test_the_snap_with_its_docker_interface_disconnected_says_so_and_how_to_connect_it():
    # the real case (qa VM, railsapps 0.1.12): the user IS in the docker group (file permissions allow), AppArmor refuses the connect
    me = os.geteuid() if hasattr(os, "geteuid") else 0
    r = _check({"/var/run/docker.sock": ("denied", "Permission denied")}, snap="railsapps",
               stat_of=_fake_stat(uid=me, mode=0o600))
    assert (r.state, r.code) == (cr.NOT_REACHABLE, cr.SNAP_INTERFACE)
    assert not r.verified
    assert "its docker interface is not connected" in r.words
    assert r.remedy == "Connect the snap's docker interface: sudo snap connect railsapps:docker"


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root passes every file permission")
def test_a_user_outside_the_docker_group_is_told_to_join_it_and_in_the_snap_also_to_connect_the_interface():
    plain = _check({"/var/run/docker.sock": ("denied", "Permission denied")}, stat_of=_fake_stat(uid=0, gid=987654, mode=0o660))
    assert (plain.state, plain.code) == (cr.NOT_REACHABLE, cr.PERMISSION_DENIED)
    assert "not allowed to use Docker's socket (/var/run/docker.sock)" in plain.words
    assert plain.remedy.startswith("Add your user to the docker group") and "snap" not in plain.remedy
    snapped = _check({"/var/run/docker.sock": ("denied", "Permission denied")}, snap="railsapps", stat_of=_fake_stat(uid=0, gid=987654, mode=0o660))
    assert snapped.code == cr.PERMISSION_DENIED
    assert "docker group" in snapped.remedy and "sudo snap connect railsapps:docker" in snapped.remedy


def test_a_socket_nobody_listens_on_means_the_engine_is_not_running():
    r = _check({"/var/run/docker.sock": ("refused", "Connection refused")})
    assert (r.state, r.code) == (cr.NOT_REACHABLE, cr.NOT_RUNNING)
    assert r.words == "Docker is not running: nothing answers at /var/run/docker.sock."
    assert r.remedy == "Start Docker: sudo systemctl start docker"
    mac = _check({"/home/u/.docker/run/docker.sock": ("refused", "Connection refused")}, platform="darwin")
    assert mac.remedy == "Start Docker Desktop."
    assert mac.words == "Docker is not running: nothing answers at ~/.docker/run/docker.sock."      # the home folder is not spelled out
    assert mac.endpoint == "/home/u/.docker/run/docker.sock"


def test_an_engine_that_does_not_answer_in_time_is_not_verified():
    r = _check({"/var/run/docker.sock": ("no_answer", "no answer within 1 s")})
    assert (r.state, r.code) == (cr.NOT_REACHABLE, cr.NO_ANSWER) and "did not answer" in r.words


def test_a_permission_refusal_is_reported_before_a_missing_socket():
    r = _check({"/run/user/1000/docker.sock": ("denied", "Permission denied")}, stat_of=_fake_stat(uid=0, gid=987654))
    assert r.code == cr.PERMISSION_DENIED and r.endpoint == "/run/user/1000/docker.sock"


def test_an_installed_command_with_no_socket_is_an_engine_that_is_not_running():
    r = _check({})
    assert (r.state, r.code, r.endpoint) == (cr.NOT_REACHABLE, cr.NOT_RUNNING, "/var/run/docker.sock")
    assert "docker command is installed, but no engine answers where it usually listens" in r.words
    assert "or it listens somewhere this check does not look" in r.words


def test_docker_and_a_podman_machine_on_a_mac_is_not_checked_when_nothing_answers():
    r = _check({}, platform="darwin", clis=("docker", "podman"))
    assert r.state == cr.NOT_CHECKED and r.runtime == "podman"


def test_a_stale_docker_socket_beside_a_podman_machine_is_not_called_docker_not_running():
    r = _check({"/home/u/.docker/run/docker.sock": ("refused", "Connection refused")}, platform="darwin", clis=("docker", "podman"))
    assert r.state == cr.NOT_CHECKED and r.runtime == "podman"
    # a refusal by permission still says so: it is the most telling answer
    d = _check({"/home/u/.docker/run/docker.sock": ("denied", "Permission denied")}, platform="darwin", clis=("docker", "podman"),
               stat_of=_fake_stat(uid=0, gid=987654))
    assert d.code == cr.PERMISSION_DENIED


def test_dockers_rootless_context_is_one_this_check_asks(tmp_path):
    (tmp_path / ".docker").mkdir()
    (tmp_path / ".docker" / "config.json").write_text('{"currentContext": "rootless"}', encoding="utf-8")
    r = cr.check(platform="linux", env=LINUX_ENV, home=str(tmp_path), snap="", which=lambda n: "/usr/bin/docker" if n == "docker" else None,
                 ping=lambda p: ("missing", ""), stat_of=_fake_stat())
    assert r.state == cr.NOT_REACHABLE and r.code == cr.NOT_RUNNING


def test_a_docker_context_this_check_does_not_ask_is_not_checked(tmp_path):
    (tmp_path / ".docker").mkdir()
    (tmp_path / ".docker" / "config.json").write_text('{"currentContext": "lima-work"}', encoding="utf-8")
    r = cr.check(platform="darwin", env={}, home=str(tmp_path), snap="", which=lambda n: "/usr/bin/docker" if n == "docker" else None,
                 ping=lambda p: ("missing", ""), stat_of=_fake_stat())
    assert r.state == cr.NOT_CHECKED and '"lima-work"' in r.words
    (tmp_path / ".docker" / "config.json").write_text('{"currentContext": "desktop-linux"}', encoding="utf-8")
    r = cr.check(platform="darwin", env={}, home=str(tmp_path), snap="", which=lambda n: "/usr/bin/docker" if n == "docker" else None,
                 ping=lambda p: ("missing", ""), stat_of=_fake_stat())
    assert r.state == cr.NOT_REACHABLE and r.code == cr.NOT_RUNNING


def test_the_snap_with_no_engine_on_the_computer_does_not_credit_its_own_bundled_command():
    r = _check({}, snap="railsapps")
    assert r.code == cr.NOT_RUNNING and "command is installed" not in r.words
    assert "Install and start Docker" in r.remedy and "sudo snap connect railsapps:docker" in r.remedy


def test_no_command_and_no_socket_is_not_found():
    r = _check({}, clis=())
    assert r.state == cr.NOT_FOUND and not r.remedy
    assert cr.describe(r) == "not found: No container runtime (Docker or Podman) was found."


def test_an_engine_this_check_cannot_ask_is_not_checked_never_verified_or_failed():
    tcp = _check({}, env={"DOCKER_HOST": "tcp://10.0.0.5:2375"})
    assert tcp.state == cr.NOT_CHECKED and not tcp.verified and not tcp.code
    win = _check({}, platform="win32", env={})
    assert win.state == cr.NOT_CHECKED and "cannot yet ask its engine" in win.words
    assert _check({}, platform="win32", env={}, clis=()).state == cr.NOT_FOUND


def test_a_runtime_whose_socket_this_check_does_not_know_is_not_checked_never_called_down():
    # Podman on macOS keeps its API socket inside its machine: nothing here asked it, so it must not read "not running" (review of #1251)
    r = _check({}, platform="darwin", clis=("podman",))
    assert r.state == cr.NOT_CHECKED and r.runtime == "podman" and not r.code and "did not ask it" in r.words
    assert "docker.sock" not in r.words


def test_a_system_that_cannot_open_a_unix_socket_is_not_checked():
    r = _check({"/tmp/d.sock": ("unsupported", "this system has no Unix sockets")}, env={"DOCKER_HOST": "unix:///tmp/d.sock"})
    assert r.state == cr.NOT_CHECKED and not r.code


def test_docker_host_on_a_unix_socket_is_asked_first():
    r = _check({"/tmp/d.sock": ("ok", "200")}, env={"DOCKER_HOST": "unix:///tmp/d.sock"})
    assert r.verified and r.endpoint == "/tmp/d.sock"


def test_the_snap_plug_named_in_the_remedy_is_the_one_the_snap_declares():
    text = (ROOT / "snap" / "snapcraft.yaml").read_text(encoding="utf-8")
    plugs = re.search(r"^\s+railsapps:\n\s+command:.*\n(?:\s+.*\n)*?\s+plugs: \[([^\]]*)\]", text, re.M)
    assert plugs and cr.SNAP_DOCKER_PLUG in [p.strip() for p in plugs.group(1).split(",")]
    assert re.search(r"^name: railsapps\b", text, re.M)


# ── the real probe on real Unix sockets ────────────────────────────────────────────────────────────────────────────

needs_unix = pytest.mark.skipif(not hasattr(socket, "AF_UNIX") or sys.platform.startswith("win"), reason="Unix sockets")


def _short_dir():
    return tempfile.mkdtemp(prefix="crt-", dir="/tmp")     # a Unix socket path must stay short (macOS: 104 bytes)


def _serve(path, reply):
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)

    def run():
        try:
            conn, _ = srv.accept()
        except OSError:                        # the test closed the listener without connecting (a refused connect)
            return
        with conn:
            conn.recv(1024)
            if reply is not None:
                conn.sendall(reply)
                return
            threading.Event().wait(3)          # accept and never answer
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return srv


@needs_unix
def test_ping_reads_a_real_engine_answer_and_its_status():
    d = _short_dir()
    ok = os.path.join(d, "ok.sock")
    srv = _serve(ok, b"HTTP/1.1 200 OK\r\nApi-Version: 1.47\r\nContent-Length: 2\r\n\r\nOK")
    try:
        assert cr.ping_socket(ok) == ("ok", "200")
    finally:
        srv.close()
    bad = os.path.join(d, "bad.sock")
    srv = _serve(bad, b"HTTP/1.1 500 Internal Server Error\r\n\r\n")
    try:
        assert cr.ping_socket(bad) == ("no_answer", "HTTP 500")
    finally:
        srv.close()


@needs_unix
def test_ping_names_a_missing_socket_a_dead_socket_and_a_silent_one():
    d = _short_dir()
    assert cr.ping_socket(os.path.join(d, "none.sock"))[0] == "missing"
    dead = os.path.join(d, "dead.sock")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(dead)
    s.close()                                  # the file stays, nobody listens: an engine that stopped
    assert cr.ping_socket(dead)[0] == "refused"
    silent = os.path.join(d, "silent.sock")
    srv = _serve(silent, None)
    try:
        assert cr.ping_socket(silent, timeout=0.3) == ("no_answer", "no answer within 0.3 s")
    finally:
        srv.close()


@needs_unix
def test_the_timeout_bounds_the_whole_exchange_not_each_read():
    d = _short_dir()
    p = os.path.join(d, "drip.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(p)
    srv.listen(1)
    stop = threading.Event()

    def drip():                                # one byte every 0.15 s and never a full status line
        try:
            conn, _ = srv.accept()
        except OSError:
            return
        with conn:
            conn.recv(1024)
            while not stop.wait(0.15):
                try:
                    conn.sendall(b"H")
                except OSError:
                    return
    threading.Thread(target=drip, daemon=True).start()
    import time
    t0 = time.monotonic()
    try:
        assert cr.ping_socket(p, timeout=0.5)[0] == "no_answer"
        assert time.monotonic() - t0 < 1.5
    finally:
        stop.set()
        srv.close()


@needs_unix
@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root passes every file permission")
def test_ping_reports_a_socket_this_user_may_not_open_as_denied():
    d = _short_dir()
    p = os.path.join(d, "locked.sock")
    srv = _serve(p, b"HTTP/1.1 200 OK\r\n\r\nOK")
    try:
        os.chmod(p, 0)
        if sys.platform == "darwin":
            os.chmod(d, 0o600)                 # macOS ignores a socket's own mode on connect; a closed folder refuses it the same way
        assert cr.ping_socket(p)[0] == "denied"
    finally:
        os.chmod(d, 0o700)
        srv.close()


# ── the snap detection every caller uses (snap_confined), with the real denied-label case ─────────────────────────

REAL_SNAP_CGROUP = ("0::/user.slice/user-501.slice/user@501.service/app.slice/"
                    "snap.railsapps.railsapps-c8b3eba4-ecb3-4710-97cd-7fc74b311c62.scope\n")
NON_SNAP_CGROUP = "0::/user.slice/user-501.slice/user@501.service/app.slice/app-gnome-firefox-4242.scope\n"


def _proc(monkeypatch, *, label=None, cgroup="", err=errno.EACCES):
    """``label``: None = both attr files refused with ``err`` (EACCES: railsapps 0.1.12 in its own strict profile); a str = the label read."""
    real_open = open

    def fake_open(path, *a, **k):
        if path in ("/proc/self/attr/apparmor/current", "/proc/self/attr/current"):
            if label is None:
                raise OSError(err, os.strerror(err), path)
            return io.StringIO(label)
        if path == "/proc/self/cgroup":
            return io.StringIO(cgroup)
        return real_open(path, *a, **k)
    monkeypatch.setattr(dc, "open", fake_open, raising=False)
    monkeypatch.setattr(sys, "platform", "linux")


def test_the_strict_snap_is_recognised_when_its_profile_refuses_to_show_its_own_label(monkeypatch):
    # #1244 tested snap_confined() with the label read mocked; in the real snap both reads are refused, and it answered False.
    _proc(monkeypatch, label=None, cgroup=REAL_SNAP_CGROUP)
    assert dc.snap_name() == "railsapps"
    assert dc.snap_confined() is True


def test_a_process_outside_any_snap_is_not_confined_when_the_label_cannot_be_read(monkeypatch):
    _proc(monkeypatch, label=None, cgroup=NON_SNAP_CGROUP)
    assert dc.snap_name() == "" and dc.snap_confined() is False


@pytest.mark.parametrize("err", [errno.ENOENT, errno.EINVAL])
def test_a_host_without_a_security_module_is_not_taken_for_a_snap_by_its_cgroup(monkeypatch, err):
    # a classic snap's terminal on a kernel with no LSM: the cgroup names a snap scope, but nothing confines the process
    _proc(monkeypatch, label=None, cgroup=REAL_SNAP_CGROUP, err=err)
    assert dc.snap_confined() is False


def test_a_readable_label_decides_alone(monkeypatch):
    _proc(monkeypatch, label="snap.railsapps.railsapps (enforce)\n", cgroup=NON_SNAP_CGROUP)
    assert dc.snap_name() == "railsapps"
    _proc(monkeypatch, label="unconfined\n", cgroup=REAL_SNAP_CGROUP)
    assert dc.snap_confined() is False


@pytest.mark.parametrize("segment", ["snap.railsapps.railsapps.scope", "snap.railsapps-c8b3.scope", "xsnap.railsapps.railsapps-1a.scope",
                                     "snap.railsapps.railsapps-c8b3eba4.service", "snap.Rails.railsapps-1a.scope"])
def test_only_a_snap_app_scope_segment_counts(monkeypatch, segment):
    _proc(monkeypatch, label=None, cgroup=f"0::/user.slice/app.slice/{segment}\n")
    assert dc.snap_confined() is False


def test_the_engine_check_words_the_snap_case_from_snap_confinement_itself(monkeypatch):
    _proc(monkeypatch, label=None, cgroup=REAL_SNAP_CGROUP)
    me = os.geteuid() if hasattr(os, "geteuid") else 0
    r = cr.check(platform="linux", env=LINUX_ENV, home="/home/u", which=lambda n: "/snap/railsapps/12/usr/bin/docker" if n == "docker" else None,
                 ping=lambda p: ("denied", "Permission denied") if p == "/var/run/docker.sock" else ("missing", ""),
                 stat_of=_fake_stat(uid=me, mode=0o600))
    assert r.code == cr.SNAP_INTERFACE and "sudo snap connect railsapps:docker" in r.remedy


# ── the posture and the report ─────────────────────────────────────────────────────────────────────────────────────

def test_a_docker_command_whose_engine_does_not_answer_is_no_container_runtime_for_the_posture():
    unreachable = cr.RuntimeCheck(cr.NOT_REACHABLE, "docker", cr.SNAP_INTERFACE, "/var/run/docker.sock", "w", "r")
    assert dp._probe_container_runtime(unreachable) == ""
    assert dp._probe_container_runtime(cr.RuntimeCheck(cr.AVAILABLE, "podman", endpoint="/x")) == "podman"
    facts = dp.DeviceFacts(platform="linux-aarch64", container_runtime=dp._probe_container_runtime(unreachable), containment_supported=True)
    posture = dp.derive(facts)
    assert posture.verdict is not dp.Verdict.VERIFIED
    assert not posture.issuable(dp.ExecutionClass.LOCAL_CONTAINER)


def _report(monkeypatch, capsys, *, engine, plat, reason):
    monkeypatch.setattr(cr, "check", lambda: engine)
    monkeypatch.setattr(dp, "_probe_platform", lambda: plat)
    monkeypatch.setattr(dp, "containment_unsupported_reason", lambda: reason)
    monkeypatch.setattr(dp, "_probe_tailscale", lambda: False)
    monkeypatch.setattr(dp, "_probe_gpu", lambda: "")
    for k in [k for k in os.environ if k.endswith("_API_KEY") or k.startswith(("LLM_", "OPENAI", "ANTHROPIC", "GROQ", "OLLAMA"))]:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("RDO_DISABLE_PAIR", "1")
    monkeypatch.setenv("AGENTIC_OS_USER_CONTEXT_DIR", tempfile.mkdtemp())   # no model chosen in the app: the llm line is not this test's subject
    rc = boot.device_report()
    return rc, capsys.readouterr().out


SNAP_ENGINE = cr.RuntimeCheck(cr.NOT_REACHABLE, "docker", cr.SNAP_INTERFACE, "/var/run/docker.sock",
                              "This snap is not allowed to reach Docker: its docker interface is not connected.",
                              "Connect the snap's docker interface: sudo snap connect railsapps:docker")


def test_the_snap_report_no_longer_claims_verified_or_allow_without_the_engine(monkeypatch, capsys):
    rc, out = _report(monkeypatch, capsys, engine=SNAP_ENGINE, plat="linux-aarch64", reason="")
    assert rc == 0
    assert re.search(r"^  device : not verified  \(linux-aarch64\)$", out, re.M), out
    assert not re.search(r"\ballow\b|\bdeny\b|local_container", out), out
    assert ("    containers        not verified: This snap is not allowed to reach Docker: its docker interface is not connected. "
            "Connect the snap's docker interface: sudo snap connect railsapps:docker") in out
    assert "step limits       supported: Linux applies" in out
    assert "containers are optional" in out


def test_the_mac_report_is_an_answer_not_an_error_and_names_nothing_it_did_not_check_as_denied(monkeypatch, capsys):
    engine = cr.RuntimeCheck(cr.NOT_FOUND, words="No container runtime (Docker or Podman) was found.")
    rc, out = _report(monkeypatch, capsys, engine=engine, plat="darwin-arm64", reason="darwin: the kernel refuses a finite RLIMIT_AS")
    assert rc == 0
    assert "device : not verified  (darwin-arm64)" in out
    assert not re.search(r"\bdeny\b|\bdenied\b|POSIX", out), out
    assert "step limits       not supported on this system: macOS does not let an app cap a process's memory (RLIMIT_AS)" in out
    assert "disk encryption   not checked: this version does not read it." in out
    assert "containers        not found: No container runtime (Docker or Podman) was found." in out


def test_wsl2_step_limits_are_credited_to_linux_not_windows():
    line = boot._step_limits_line("", "windows-wsl2-x86_64")
    assert line.startswith("supported: Linux (WSL2) applies") and "Windows applies" not in line
    assert "refused here" in boot._step_limits_line("darwin: x", "darwin-arm64")


def test_verified_needs_an_engine_that_answered_and_the_step_limits(monkeypatch, capsys):
    engine = cr.RuntimeCheck(cr.AVAILABLE, "docker", endpoint="/var/run/docker.sock", words="Docker answered at /var/run/docker.sock.")
    rc, out = _report(monkeypatch, capsys, engine=engine, plat="linux-x86_64", reason="")
    assert rc == 0
    assert "device : verified  (linux-x86_64)" in out and "containers        verified: Docker answered at /var/run/docker.sock." in out
    assert "note:" not in out
