"""Static guards for the sidecar lifecycle wiring (R0-prime defect b). No GUI, no Rust toolchain needed.

Behaviour is covered by the Rust tests in deploy/launcher/src-tauri/src/lifecycle.rs (`cargo test`) and by
tests/test_sidecar_main_lifecycle.py; this file only keeps the two halves from drifting apart.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAIN_RS = ROOT / "deploy" / "launcher" / "src-tauri" / "src" / "main.rs"
SIDECAR_MAIN = ROOT / "packaging" / "sidecar_main.py"


def test_launcher_and_sidecar_agree_on_the_stdin_tether_flag():
    flag = "--exit-on-stdin-eof"
    assert flag in MAIN_RS.read_text(encoding="utf-8").replace("\n", " ")
    assert flag in SIDECAR_MAIN.read_text(encoding="utf-8")


def test_launcher_stops_the_sidecar_on_exit_and_never_kills_only_the_bootloader():
    rs = MAIN_RS.read_text(encoding="utf-8")
    assert "RunEvent::Exit" in rs, "no exit hook: quitting would leave the control plane running"
    assert "child.kill()" not in rs, "stop must go through lifecycle::ManagedChild (whole tree)"
    lifecycle = (MAIN_RS.parent / "lifecycle.rs").read_text(encoding="utf-8")
    assert "process_group(0)" in lifecycle and "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE" in lifecycle


# ---- capability handshake wiring (stage 2) -----------------------------------------------------

SRC = ROOT / "deploy" / "launcher" / "src-tauri" / "src"
LAUNCHER = ROOT / "deploy" / "launcher"


def _src(name: str) -> str:
    return (SRC / name).read_text(encoding="utf-8")


def test_launcher_spawns_with_an_os_chosen_port_and_the_stdout_handoff():
    launch = _src("launch.rs")
    assert '"PROJECTS_PORT", "0"' in launch and '"AGENTIC_OS_HANDOFF", "stdout"' in launch
    # the legacy fixed port is gone from the launcher
    main = _src("main.rs")
    assert "8787" not in main and "const URL" not in main


def test_nothing_is_trusted_or_opened_before_the_handshake():
    launch = _src("launch.rs")
    assert launch.index("capability::read_handoff") < launch.index("prove_sidecar(handoff.port") < launch.index("Ok(Running")
    main = _src("main.rs")
    assert main.index("capability::open_signin") < main.index("open_address(&app, &url, true)")
    assert main.index("opener::write_redirect") < main.index("open_in_browser(&file)")


def test_the_url_carries_only_a_transaction_id_in_its_fragment_and_nothing_is_logged():
    """docs/LOCAL_API_SECURITY.md 4.3: the launcher never puts a redeemable credential in a URL; it mints no launch code."""
    cap = _src("capability.rs")
    assert '"http://127.0.0.1:{port}{base_path}/#tx={}"' in cap and "#lc=" not in cap.split("#[cfg(test)]")[0]
    assert "/api/local/launch-code" not in cap and "fn mint_launch_code" not in cap
    for name in ("main.rs", "launch.rs", "capability.rs", "lifecycle.rs", "opener.rs"):
        text = _src(name)
        non_test = text.split("#[cfg(test)]")[0]
        assert "println!" not in non_test and "eprintln!" not in non_test and "dbg!" not in non_test, name
        assert "log::" not in non_test and "tracing::" not in non_test, name


def test_the_webview_never_loads_the_sidecar_origin():
    main = _src("main.rs")
    assert "WebviewWindow" not in main and "navigate(" not in main and ".eval(" not in main


# ---- stage 3: security review fixes (SR-01, SR-03, SR-07) --------------------------------------


def test_sr01_no_credential_reaches_a_command_line_on_macos_and_windows():
    main = _src("main.rs")
    # macOS and Windows: the OS opener gets a file path; the URL builder is only used to fill the private redirect page.
    # Linux is the documented exception (SNAP-B1, test_snap_b1_* below and docs/LOCAL_API_SECURITY.md 4.3.1).
    assert "fn open_in_browser(file: &std::path::Path)" in main
    assert "open_in_browser(&capability::launch_url" not in main
    assert 'vec![url]' not in main and 'url]' not in main.split("fn open_in_browser")[1].split("\n}\n")[0]
    opener = _src("opener.rs")
    assert "0o600" in opener and "0o700" in opener and "create_new(true)" in opener
    assert "cleanup_all()" in main and "remove_after(" in main


def test_sr03_the_sidecar_is_stopped_only_for_a_failed_handshake():
    main = _src("main.rs")
    body = main.split("async fn open_ui")[1].split("async fn legacy_service_warning")[0]
    assert body.count("server.stop()") == 1
    arm = body.split("Err(e @ capability::OpenError::Untrusted(_))")[1].split("Err(capability::OpenError::Busy)")[0]
    assert "server.stop()" in arm
    assert "busy" in body.lower()
    cap = _src("capability.rs").split("#[cfg(test)]")[0]
    assert "MAX_OPEN_ATTEMPTS: usize = 3" in cap and "s.min(5)" in cap


def test_sr07_legacy_listener_is_only_reported_never_adopted_or_killed():
    launch = _src("launch.rs").split("#[cfg(test)]")[0]
    assert "LEGACY_PORT: u16 = 8787" in launch and "from_millis(300)" in launch
    main = _src("main.rs")
    assert "legacy_service_warning" in main
    ui = (ROOT / "deploy" / "launcher" / "ui" / "app.js").read_text(encoding="utf-8")   # the page logic is external since RC3 (CSP)
    assert 'invoke("legacy_service_warning")' in ui


def test_n03_start_path_distinguishes_busy_from_untrusted():
    launch = _src("launch.rs").split("#[cfg(test)]")[0]
    assert "prove_sidecar(handoff.port" in launch and "START_VERIFY_DEADLINE: Duration = Duration::from_secs(30)" in launch
    assert "capability::handshake(&handoff" not in launch, "the start path must not map every handshake error to untrusted"
    cap = _src("capability.rs").split("#[cfg(test)]")[0]
    assert "Transient(u16)" in cap and "429 | 500..=599" in cap


# ---- SNAP-B1: Linux opens the loopback URL; the window claims only what the opener reported --------------------------


def test_snap_b1_linux_hands_the_browser_the_url_never_a_file_it_may_not_read():
    opener = _src("opener.rs").split("#[cfg(test)]\nmod tests")[0]
    assert 'pub const OPENS_URL_DIRECTLY: bool = cfg!(target_os = "linux");' in opener
    cmd = opener.split("pub fn url_opener_command")[1].split("\n}\n")[0]
    assert "let ok = if launch { launch_url_ok(url) } else { link_url_ok(url) };" in cmd   # the shape the caller asked for, only
    assert '(SNAP_OPENER, vec!["user-open".into(), url.into()])' in cmd and '("xdg-open", vec![url.into()])' in cmd
    assert 'pub const SNAP_OPENER: &str = "/usr/bin/snapctl";' in opener   # absolute: nothing the snap stages can stand in
    main = _src("main.rs")
    address = main.split("fn open_address(")[1].split("\n}\n")[0]
    assert address.index("if opener::OPENS_URL_DIRECTLY") < address.index("app_cache_dir()")  # no file is written on Linux
    assert "opener::url_opener_command(url, launch, opener::in_snap())" in address


def test_snap_b1_the_openers_output_goes_nowhere_and_its_answer_is_waited_for():
    opener = _src("opener.rs").split("#[cfg(test)]\nmod tests")[0]
    quiet = opener.split("pub fn spawn_quiet")[1].split("\n}\n")[0]
    assert "stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null())" in quiet
    main = _src("main.rs")
    # every opener in the default flavour goes through spawn_quiet / run_opener: no bare .spawn() of an opener
    for fn in ("fn open_address(", "fn open_in_browser("):
        body = main.split(fn)[1].split("\n}\n")[0]
        assert ".spawn()" not in body and ("opener::run_opener(" in body or "opener::wait_opener(" in body), fn


def test_snap_b1_the_window_says_opened_only_when_the_opener_confirmed():
    js = (LAUNCHER / "ui" / "app.js").read_text(encoding="utf-8")
    start = js.split("const startAndOpen = ")[1].split("\n  };\n")[0]
    assert start.count("opened in your browser") == 1
    assert 'if (r.opened === "confirmed") { say("Running at " + url + " — opened in your browser."' in start
    assert "showLink(r.link)" in start                                     # otherwise: the app's plain address to open by hand
    assert "type the code it shows into this window" in start
    assert "r.revoke_failed" in start
    assert "console." not in js
    html = (LAUNCHER / "ui" / "index.html").read_text(encoding="utf-8")
    assert 'id="signin-link" hidden' in html and 'id="signin-link-url"' in html and "readonly" in html
    main = _src("main.rs")
    answer = main.split("fn open_answer(")[1].split("\n}\n")[0]
    assert 'if matches!(opened, opener::Opened::Confirmed) { "" } else { link }' in answer
    # the address on request is the plain page address: no transaction, no secret, and nothing is opened
    ui = main.split("async fn open_ui")[1].split("\n}\n")[0]
    link_only = ui.split("if link_only == Some(true) {")[1].split("}")[0]
    assert '"link": page' in link_only and "open_" not in link_only.replace('"opened"', "")
    assert ui.index("if link_only == Some(true)") < ui.index("capability::open_signin")
    assert 'let page = capability::plain_url(port, &base_path) + "/";' in ui
    # a failed hand-off revokes the transaction; a started one is left alone
    revoke = ui.split("if matches!(opened, opener::Opened::Failed(_)) {")[1].split("\n    }")[0]
    assert "capability::revoke_signin(port, &secret, &signin)" in revoke
    assert "revoke_failed = !matches!(r, Ok(Ok(_)));" in revoke                # and says so when the revoke did not get through
    # B8-01 N-L5: and why saved keys cannot be read; W-N2: a key that does not open them; W-C7: whether there are any
    # N-D4: and whether unlocking may help
    assert ("Ok(open_answer(&opened, &page, revoke_failed, &KeyNote { problem: &key_problem, mismatch: &key_mismatch, saved: key_saved, unlock }))"
            in ui) and "let unlock = !credentials_key::unlock_does_not_help(&key_problem);" in ui


def test_snap_b1_the_snap_stages_no_xdg_open_of_its_own():
    yaml = (ROOT / "snap" / "snapcraft.yaml").read_text(encoding="utf-8")
    staged = yaml.split("stage-packages:")[1].split("prime:")[0]
    assert not re.search(r"^\s*-\s*xdg-utils\b", staged, re.M), "a staged xdg-open shadows the base's snap-aware one"
