"""Static guards for the launcher shell (R0-prime defect c). No GUI, no Rust toolchain needed.

(c) `ui/index.html` calls `window.__TAURI__.core.invoke`. Tauri 2 only injects `window.__TAURI__` when
`app.withGlobalTauri` is true; v0.3.2 did not set it, so every button was dead (the shipped binary had 0
`__TAURI_IIFE__` markers). The compiled-in check lives in the Rust test
`the_global_tauri_api_is_compiled_in` (cargo test) and the binary check in the R0-prime report; this
file is the cheap CI guard that needs neither.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

LAUNCHER = Path(__file__).resolve().parents[1] / "deploy" / "launcher"
CONF = LAUNCHER / "src-tauri" / "tauri.conf.json"
UI = LAUNCHER / "ui"
MAIN_RS = LAUNCHER / "src-tauri" / "src" / "main.rs"


def _conf() -> dict:
    return json.loads(CONF.read_text(encoding="utf-8"))


def _ui_pages():
    pages = sorted(UI.glob("*.html"))
    assert pages, "the launcher UI is expected under deploy/launcher/ui"
    return pages


def _ui_sources():
    """The page and its scripts: since RC3 the page logic is the external ui/app.js (no inline script, CSP script-src 'self')."""
    return _ui_pages() + sorted(UI.glob("*.js"))


def test_ui_uses_the_global_tauri_object():
    # If this ever stops being true (UI moves to bundled @tauri-apps/api imports) the next test
    # becomes optional; until then it is the thing that needs the flag.
    assert any("window.__TAURI__" in p.read_text(encoding="utf-8") for p in _ui_sources())


def test_with_global_tauri_is_enabled_whenever_the_ui_uses_window_tauri():
    uses_global = any("window.__TAURI__" in p.read_text(encoding="utf-8") for p in _ui_sources())
    app = _conf()["app"]
    assert (not uses_global) or app.get("withGlobalTauri") is True, (
        "ui/*.html uses window.__TAURI__ but app.withGlobalTauri is not true: every button would be dead"
    )


def test_with_global_tauri_key_is_the_documented_camelcase_app_property():
    conf = _conf()
    assert conf["app"]["withGlobalTauri"] is True
    assert "withGlobalTauri" not in conf  # a top-level key would be silently ignored/rejected
    assert not any("with_global_tauri" in k or "with-global-tauri" in k for k in conf["app"])


def test_every_command_the_ui_invokes_is_registered_in_the_rust_handler():
    html = "\n".join(p.read_text(encoding="utf-8") for p in _ui_sources())
    used = set(re.findall(r'(?:invoke|run)\(\s*"([a-z_]+)"', html))
    assert {"device_report", "start_native", "stop_native", "docker_available", "about_info", "about_text", "flavour"} <= used
    # B-M4: the Apps view has no fixed list of apps or ports of its own; its rows are the configuration's (the imported manifest)
    assert not used & {"linked_apps_list", "linked_apps_set_url", "linked_apps_status", "linked_app_open"}
    assert {"folders_available", "folders_list", "folders_choose", "folders_remove"} <= used
    assert {"model_status", "model_detect", "model_list", "model_use_local", "model_set_remote", "model_test", "model_remove"} <= used
    assert {"config_action", "linked_urls_status", "linked_url_open"} <= used
    default, mas = _handler_commands("default"), _handler_commands("mas")
    assert used <= set(default) | set(mas), f"UI invokes unregistered commands: {used - set(default) - set(mas)}"
    rs_all = "\n".join(p.read_text(encoding="utf-8") for p in sorted((LAUNCHER / "src-tauri" / "src").glob("*.rs")))
    for name in used:
        assert re.search(rf"#\[tauri::command\]\s*(?:pub\s+)?(?:async\s+)?fn {name}\b", rs_all), name


# --------------------------------------------------------------------------- RC3: window name, CSP, capability, page structure
SRC = LAUNCHER / "src-tauri"
EXPECTED_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src data:; connect-src ipc: http://ipc.localhost; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'; object-src 'none'"
)


MAS_CFG = '#[cfg(feature = "mas")]'
NOT_MAS_CFG = '#[cfg(not(feature = "mas"))]'


def _handler_entries() -> list[tuple[str, str | None]]:
    """(command, cfg) for every entry of the one `generate_handler!` list; cfg is "mas", "default" or None (both flavours)."""
    rs = MAIN_RS.read_text(encoding="utf-8")
    assert rs.count("generate_handler![") == 1
    body = re.search(r"generate_handler!\[(.*?)\]\)", rs, re.S).group(1)
    out = []
    for item in (c.strip() for c in body.split(",")):
        if not item:
            continue
        lines = [ln.strip() for ln in item.splitlines() if ln.strip()]
        attrs, name = lines[:-1], lines[-1]
        assert all(a in (MAS_CFG, NOT_MAS_CFG) for a in attrs) and len(attrs) <= 1, item
        out.append((name.split("::")[-1], {MAS_CFG: "mas", NOT_MAS_CFG: "default"}.get(attrs[0]) if attrs else None))
    return out


def _handler_commands(flavour: str = "default") -> list[str]:
    """The commands compiled into one flavour's handler."""
    return [c for c, f in _handler_entries() if f in (None, flavour)]


def _build_rs_list(name: str) -> list[str]:
    build_rs = (SRC / "build.rs").read_text(encoding="utf-8")
    return re.findall(r'"([a-z_]+)",', re.search(rf"{name}: &\[&str\] = &\[(.*?)\];", build_rs, re.S).group(1))


def test_the_csp_is_the_exact_restrictive_policy():
    sec = _conf()["app"]["security"]
    assert sec["csp"] == EXPECTED_CSP
    directives = {d.split()[0]: d.split()[1:] for d in sec["csp"].split(";") if d.strip()}
    assert directives["default-src"] == ["'none'"]
    assert directives["script-src"] == ["'self'"] and directives["style-src"] == ["'self'"]
    assert directives["connect-src"] == ["ipc:", "http://ipc.localhost"]
    assert directives["base-uri"] == ["'none'"] and directives["form-action"] == ["'none'"]
    assert directives["frame-ancestors"] == ["'none'"] and directives["object-src"] == ["'none'"]
    for sources in directives.values():
        for banned in ("'unsafe-inline'", "'unsafe-eval'", "*", "https:", "http:", "blob:", "filesystem:", "ws:", "wss:"):
            assert banned not in sources, (banned, sources)
    assert "devCsp" not in sec and "dev-csp" not in sec, "a dev-only policy would let a looser one run in development builds"
    assert "dangerousDisableAssetCspModification" not in sec
    assert not sec.get("assetProtocol", {}).get("enable", False)
    assert sec["headers"]["X-Content-Type-Options"] == "nosniff"


def test_the_page_is_external_script_and_style_only():
    """No inline script/style/handler anywhere in ui/: the CSP has no 'unsafe-inline' to allow them."""
    for page in _ui_pages():
        html = page.read_text(encoding="utf-8")
        assert re.findall(r"<script\b[^>]*>", html) == ['<script src="app.js" defer>'], page
        assert re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.S) == [""], "inline script body"
        assert "<style" not in html and not re.search(r"\sstyle\s*=", html), "inline style"
        assert not re.search(r"<[a-z][^>]*\son[a-z]+\s*=", html, re.I), "inline event handler"
        assert "javascript:" not in html and "<iframe" not in html and "<form" not in html and "<object" not in html
        assert not re.search(r"""(?:src|href|action)\s*=\s*["']\s*(?:https?:)?//""", html), "external reference"
        assert 'rel="stylesheet" href="app.css"' in html
    js = (UI / "app.js").read_text(encoding="utf-8")
    for banned in ("eval(", "new Function", "innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "javascript:", "http://", "https://", "fetch(", "XMLHttpRequest", "WebSocket", "window.open", "confirm(", "alert(", "prompt("):
        assert banned not in js, banned      # native dialogs are silent no-ops in the macOS launcher webview
    assert sorted(p.name for p in UI.iterdir()) == ["app.css", "app.js", "index.html"], "only these files may be served to the webview"


def test_window_and_page_are_named_agentic_apps_r0_prime_and_the_re_mark_is_not_used():
    ident = json.loads((LAUNCHER.parents[1] / "packaging" / "identity.json").read_text(encoding="utf-8"))["r0prime"]
    conf = _conf()
    assert conf["productName"] == ident["product_name"] == "Agentic Apps R0-prime"
    assert conf["app"]["windows"][0]["title"] == "Agentic Apps R0-prime"
    html = (UI / "index.html").read_text(encoding="utf-8")
    assert "<title>Agentic Apps R0-prime</title>" in html and "<h1>Agentic Apps R0-prime</h1>" in html
    assert "ReDevOps" not in html and "ReDevOps" not in (UI / "app.js").read_text(encoding="utf-8")
    assert "Private candidate, release line r0-prime." in html
    # D-LIC-11 (unresolved): no logo or icon reference anywhere in the launcher page; only an empty data: favicon
    page_text = html + (UI / "app.css").read_text(encoding="utf-8") + (UI / "app.js").read_text(encoding="utf-8")
    assert not re.search(r"<img|<svg|\.png|\.ico|\.icns|\.svg|url\(", page_text, re.I)
    assert '<link rel="icon" href="data:," />' in html


def test_capability_grants_exactly_the_apps_own_commands_and_nothing_else():
    cap = json.loads((SRC / "capabilities" / "default.json").read_text(encoding="utf-8"))
    assert sorted(p.name for p in (SRC / "capabilities").iterdir()) == ["default.json"], "one capability file"
    assert cap["windows"] == ["main"] and "webviews" not in cap and "remote" not in cap and "platforms" not in cap
    perms = cap["permissions"]
    assert all(isinstance(p, str) for p in perms), "no scoped (object) permission"
    assert not [p for p in perms if ":" in p or not p.startswith("allow-")], perms
    commands = _handler_commands("default")
    assert sorted(perms) == sorted("allow-" + c.replace("_", "-") for c in commands)
    # the generated per-command permissions come from build.rs; for the default flavour that is APP_COMMANDS +
    # DEFAULT_ONLY_COMMANDS, which must equal the default handler list
    listed = _build_rs_list("APP_COMMANDS") + _build_rs_list("DEFAULT_ONLY_COMMANDS")
    assert sorted(listed) == sorted(commands)
    build_rs = (SRC / "build.rs").read_text(encoding="utf-8")
    assert "app_manifest(" in build_rs and ".commands(commands)" in build_rs


# --------------------------------------------------------------------------- the Mac App Store flavour (cargo feature `mas`)
DOCKER_WORDS = ("docker", "compose", "install", "purge")


def test_the_two_flavours_keep_build_rs_the_handler_and_their_capabilities_in_sync():
    shared, default_only, mas_only = _build_rs_list("APP_COMMANDS"), _build_rs_list("DEFAULT_ONLY_COMMANDS"), _build_rs_list("MAS_ONLY_COMMANDS")
    assert not set(shared) & set(default_only) and not set(shared) & set(mas_only) and not set(default_only) & set(mas_only)
    entries = _handler_entries()
    assert len(entries) == len({c for c, _ in entries}), "a command is listed twice"
    assert sorted(c for c, f in entries if f is None) == sorted(shared), "ungated handler entries = APP_COMMANDS"
    assert sorted(c for c, f in entries if f == "default") == sorted(default_only)
    assert sorted(c for c, f in entries if f == "mas") == sorted(mas_only)
    assert "flavour" in shared
    # the mas capability: its own directory (tauri-build reads capabilities/** for the default flavour only), granting
    # exactly the mas handler list
    assert sorted(p.name for p in (SRC / "capabilities-mas").iterdir()) == ["mas.json"]
    cap = json.loads((SRC / "capabilities-mas" / "mas.json").read_text(encoding="utf-8"))
    assert cap["identifier"] == "mas" and cap["windows"] == ["main"]
    assert "webviews" not in cap and "remote" not in cap and "platforms" not in cap
    perms = cap["permissions"]
    assert all(isinstance(p, str) and p.startswith("allow-") and ":" not in p for p in perms), perms
    assert sorted(perms) == sorted("allow-" + c.replace("_", "-") for c in _handler_commands("mas"))
    build_rs = (SRC / "build.rs").read_text(encoding="utf-8")
    assert 'var_os("CARGO_FEATURE_MAS")' in build_rs and 'capabilities_path_pattern("./capabilities-mas/**/*")' in build_rs
    assert "cargo:rerun-if-changed=capabilities-mas" in build_rs


def test_the_mas_handler_and_capability_have_no_docker_compose_or_install_command():
    mas = _handler_commands("mas")
    perms = json.loads((SRC / "capabilities-mas" / "mas.json").read_text(encoding="utf-8"))["permissions"]
    for word in DOCKER_WORDS:
        assert not [c for c in mas if word in c], (word, mas)
        assert not [p for p in perms if word in p], (word, perms)
    assert {"docker_available", "advanced_docker_up", "advanced_docker_down", "advanced_docker_purge",
            "list_installable_apps", "apps_status", "apply_selected_apps"} <= set(_handler_commands("default")) - set(mas)


def _top_level_items(rs: str) -> list[str]:
    """Split the non-test part of a Rust file into its top-level items (attributes and doc comments included), by
    brace depth with string literals and line comments removed. Good enough for this file; a misparse fails loudly."""
    items, cur, depth = [], [], 0
    for line in rs.split("#[cfg(test)]\nmod tests")[0].splitlines():
        code = re.sub(r'"(?:\\.|[^"\\])*"', '""', line)
        code = re.sub(r"'(?:\\.|[^'\\])'", "''", code).split("//")[0]
        if depth == 0 and not line.strip() and cur:
            items.append("\n".join(cur))
            cur = []
            continue
        cur.append(line)
        depth += code.count("{") - code.count("}")
        assert depth >= 0, line
    if cur:
        items.append("\n".join(cur))
    assert depth == 0
    return items


def test_every_item_that_drives_docker_or_compose_is_compiled_out_of_the_mas_flavour():
    rs = MAIN_RS.read_text(encoding="utf-8")
    start, end = "// ── Advanced: Docker capability", "// ── Apps, every flavour"
    assert rs.count(start) == 1 and rs.count(end) == 1
    gated_region = 0
    for item in _top_level_items(rs):
        code_lines = [ln for ln in item.splitlines() if ln.strip() and not ln.lstrip().startswith("//")]
        if not code_lines:
            continue                                                   # a comment block
        code = "\n".join(ln.split("//")[0] for ln in code_lines)
        first = code_lines[0].strip()
        # the external-agents block sits inside that region of the file and belongs to both flavours
        shared = re.search(r"^(?:#\[tauri::command\]\n)?(?:const AGENT_CLIENTS|fn agent(?:s_list|s_connect|s_disconnect|_name_ok|_id_ok)\b)", code, re.M)
        in_region = rs.index(start) < rs.index(item) < rs.index(end) and not shared
        names_docker = re.search(r'"docker"|compose|INSTALLABLE_APPS|APPS_REQUIRED_ENV|bundle_dir\(\)', code) and "generate_handler![" not in code
        if in_region or names_docker:
            assert first == NOT_MAS_CFG, f"not compiled out of the mas flavour:\n{item[:300]}"
            gated_region += in_region
    assert gated_region >= 20, gated_region                            # the Docker and Apps sections, item by item
    assert f"{NOT_MAS_CFG}\nuse std::collections::HashSet;" in rs      # used by apps_status only
    # the mas-only code (deployment mechanics: the sandbox's folders, LaunchServices, the Store identity) is gated the other way
    for name in ("open_with_launch_services", "store_identity"):
        assert re.search(rf'#\[cfg\(feature = "mas"\)\]\n(?:#\[tauri::command\]\n)?(?:async )?fn {name}\b', rs), name
    # the Folders view is in both flavours since release finding SNAP-B2 (the strict snap reads the folders the person chose through the
    # desktop's file chooser): each command is ungated and picks its store inside, the bookmarks in the mas flavour, the portal on Linux
    for name in ("folders_available", "folders_list", "folders_choose", "folders_remove", "folders_record"):
        m = re.search(rf'\n((?:#\[[^\n]*\]\n)*)(?:async )?fn {name}\b', rs)
        assert m and "feature" not in m.group(1) and "target_os" not in m.group(1), name
        body = rs[m.end():].split("\n}\n")[0]
        assert 'cfg(feature = "mas")' in body and 'cfg(all(target_os = "linux", not(feature = "mas")))' in body, name
    # ... and the views a person configures the installation with are the same in both flavours: never gated
    for name in ("linked_urls_status", "linked_url_open", "credentials_master_key", "run_sidecar_command", "sidecar_action", "model_action", "model_status",
                 "model_detect", "model_list", "model_use_local", "model_set_remote", "model_test", "model_remove", "config_action"):
        m = re.search(rf'\n((?:#\[[^\n]*\]\n)*)(?:async )?fn {name}\b', rs)
        assert m and "feature" not in m.group(1), name
    for module in ("linked_apps", "model_config", "credentials_key", "config_cmd"):
        assert f"\nmod {module};" in rs and f'))]\nmod {module};' not in rs, module
    assert '#[cfg(any(feature = "mas", test))]\nmod folder_grants;' in rs
    # opening a linked app: LaunchServices in the Store flavour; in the default one `open_address` (the address itself on Linux,
    # SNAP-B1; the private redirect file on macOS and Windows), with the opener's answer reported
    assert '#[cfg(feature = "mas")]\nasync fn open_link(' in rs and '#[cfg(not(feature = "mas"))]\nasync fn open_link(' in rs
    default_open = rs.split('#[cfg(not(feature = "mas"))]\nasync fn open_link(')[1].split("\n}\n")[0]
    assert "open_address(&app, &url, false)" in default_open and "spawn_blocking" in default_open
    assert "Command" not in default_open
    address = rs.split("fn open_address(")[1].split("\n}\n")[0]
    assert "opener::write_link_redirect(&dir, url)" in address and "open_in_browser(&file)" in address
    assert '#[cfg(all(feature = "mas", not(target_os = "macos")))]\ncompile_error!' in rs


def test_the_mas_opener_writes_no_file_and_spawns_no_process():
    """M3 / SR-01 for the mas flavour: open_ui hands the launch URL to LaunchServices (NSWorkspace openURL:); no redirect
    file, no `open` process, no Command. The default flavour keeps the redirect file (test_launcher_lifecycle_static.py)."""
    rs = MAIN_RS.read_text(encoding="utf-8")
    body = rs.split("async fn open_ui")[1].split("\n}\n")[0]
    mas_arm, default_arm = body.split('#[cfg(feature = "mas")]')[1].split(NOT_MAS_CFG)
    assert "open_with_launch_services(&app, url, true)" in mas_arm
    assert body.index("let url = capability::launch_url(port, &base_path, &signin);") < body.index('#[cfg(feature = "mas")]')
    assert "write_redirect" not in mas_arm and "Command" not in mas_arm and "open_in_browser" not in mas_arm
    assert "open_address" not in mas_arm
    assert "open_address(&app, &url, true)" in default_arm
    helper = rs.split("fn open_with_launch_services")[1].split("\n}\n")[0]
    assert "run_on_main_thread" in helper and "Command" not in helper
    assert "opener::launch_services::open_launch_url(&url)" in helper
    opener = (SRC / "src" / "opener.rs").read_text(encoding="utf-8").split("#[cfg(test)]\nmod tests")[0]
    ls = opener.split("pub mod launch_services")[1].split("\n}\n")[0]
    assert "NSWorkspace::sharedWorkspace().openURL(&u)" in ls
    assert "Command" not in ls and "std::fs" not in ls and "write" not in ls
    assert "if !super::launch_url_ok(url)" in ls
    assert '#[cfg(all(feature = "mas", target_os = "macos"))]\npub mod launch_services' in opener


def test_the_macos_dependencies_are_macos_only_already_resolved_and_app_kit_is_mas_only():
    cargo = (SRC / "Cargo.toml").read_text(encoding="utf-8")
    # objc2-app-kit: LaunchServices and the Folders view (mas only); block2/objc2/objc2-foundation: the https probe's NSURLSession
    # delegate (both flavours); core-foundation: the Keychain queries of the credential store's master key (both flavours)
    assert 'mas = ["dep:objc2-app-kit"]' in cargo
    mac = cargo.split("[target.'cfg(target_os = \"macos\")'.dependencies]")[1].split("\n[")[0]
    assert re.search(r'^objc2-app-kit = \{ version = "[0-9.]+", optional = true', mac, re.M)
    for crate in ("block2", "core-foundation", "objc2", "objc2-foundation"):
        assert re.search(rf'^{crate} = (?:"[0-9.]+"|\{{ version = "[0-9.]+", default-features = false)', mac, re.M), crate
    assert mac.count("default-features = false") == 2
    linux = cargo.split("[target.'cfg(target_os = \"linux\")'.dependencies]")[1].split("\n[")[0]
    assert re.findall(r"^[a-z0-9-]+ = ", linux, re.M) == ["dbus = "], linux
    assert '"Win32_Security_Credentials",' in cargo.split("[target.'cfg(windows)'.dependencies]")[1]
    lock = (SRC / "Cargo.lock").read_text(encoding="utf-8")
    for crate in ("block2", "core-foundation", "objc2", "objc2-foundation", "objc2-app-kit", "dbus"):
        assert f'name = "{crate}"' in lock, f"{crate} must already be in the resolved tree"
    assert "objc2-uniform-type-identifiers" not in lock and 'name = "secret-service"' not in lock and 'name = "keyring"' not in lock


def test_the_mas_folders_view_uses_the_system_panel_a_bookmark_and_the_tether_pipe_only():
    """docs/release/MAC_APP_STORE.md section 12: the launcher holds the access (security-scoped bookmark, resolved and accessed at
    every start); the sidecar is told which folders on its stdin and never gets a bookmark, a file or an environment variable."""
    fg = (SRC / "src" / "folder_grants.rs").read_text(encoding="utf-8").split("#[cfg(test)]")[0]      # the code, without either test module
    native = fg.split("mod native {")[1]
    assert "NSOpenPanel::openPanel(mtm)" in native and "setCanChooseFiles(false)" in native and "setCanChooseDirectories(true)" in native
    assert "NSURLBookmarkCreationOptions::WithSecurityScope | NSURLBookmarkCreationOptions::SecurityScopeAllowOnlyReadAccess" in native
    assert "NSURLBookmarkResolutionOptions::WithSecurityScope" in native and "startAccessingSecurityScopedResource" in native
    assert "stopAccessingSecurityScopedResource" in native.split("impl Drop for Held")[1].split("\n    }\n")[0]
    assert "Command" not in fg and "std::env" not in fg and "set_var" not in fg
    assert '#[cfg(feature = "mas")]\npub use native::Grants;' in fg and '#[cfg(feature = "mas")]\nmod native {' in fg
    rs = MAIN_RS.read_text(encoding="utf-8")
    assert rs.count('"--folder-grants-on-stdin"') == 1
    # the flag and the record: the mas flavour and the strict snap (folders_available), never another build
    assert 'if folders_available() {\n        cmd.arg("--folder-grants-on-stdin");\n    }' in rs
    assert 'if folders_available() {\n        let _ = running.child.send_line(&folders_record(&app));\n    }' in rs
    assert '#[cfg(feature = "mas")]\n        if let tauri::RunEvent::Opened { urls } = &event {' in rs
    # the tether pipe carries only the key record and the grants records; the other send_line is the `model` command's own request pipe
    assert "send_line" not in rs.replace("running.child.send_line", "").replace("if child.send_line(input).is_err()", "")
    lifecycle = (SRC / "src" / "lifecycle.rs").read_text(encoding="utf-8")
    assert '\n    pub fn send_line' in lifecycle and ')]\n    pub fn send_line' not in lifecycle         # the key record: every flavour


def test_the_mas_build_names_itself_as_its_store_record_and_shows_no_candidate_or_docker_wording():
    """App Review Guidelines 2.3.8 (the name matches the App Store record) and 2.2 (no beta or candidate wording): the mas launcher
    sets the window title at start (the overlay may not touch app.*) and the page swaps its heading and taglines when the
    launcher answers `flavour` with "mas". The default build's page is unchanged."""
    rs = MAIN_RS.read_text(encoding="utf-8")
    assert '#[cfg(feature = "mas")]\nconst STORE_WINDOW_TITLE: &str = "rAIls Apps";' in rs
    setup = rs.split("let builder = builder.manage(folder_grants::Grants::default()).setup(|app| {")[1].split("\n    });")[0]
    assert "window.set_title(STORE_WINDOW_TITLE)" in setup
    assert json.loads((SRC / "tauri.mas.conf.json").read_text(encoding="utf-8"))["productName"] == "rAIls Apps"
    js = (UI / "app.js").read_text(encoding="utf-8")
    assert 'const STORE_NAME = "rAIls Apps";' in js and "if (!isMas) return;\n    applyStoreText();" in js
    store = js.split("const applyStoreText = () => {")[1].split("\n  };")[0]
    for needle in ("document.title = STORE_NAME", 'document.querySelector("header h1").textContent = STORE_NAME',
                   '$("tagline").textContent', '$("release-line").remove()', '$("about-private-note").textContent'):
        assert needle in store, needle
    assert "Docker" not in store and "candidate" not in store.lower() and "r0-prime" not in store.lower()
    # About / Legal: the record is the default build's; the facts show the Store name, the bundle's own version, build number and
    # identifier (store_identity), and no release line, candidate build mode or launcher version
    facts = js.split("const factRows = (rec) => {")[1].split("\n  };")[0]
    for needle in ('["Product", isMas ? STORE_NAME : str(p.name)]', '["Version", isMas ? str(st.version) : str(p.version)]',
                   '["Release line", isMas ? "" : str(p.release_line)]', '["Build", isMas ? str(st.build) : releaseLabel(rec)]',
                   '["Bundle identifier", isMas ? str(st.bundle_identifier) : str(p.bundle_identifier)]',
                   '["Launcher version", isMas ? "" : str(obj(p.launcher).version)]', "if (!v) continue;"):
        assert needle in facts, needle
    assert 'storeIdentity = obj(JSON.parse(await invoke("store_identity")))' in js and "await flavourKnown;" in js
    source = js.split("const sourceBlock = (rec) => {")[1].split("\n  };")[0]
    assert 'isMas ? "Source access for this build is not published yet." : "Source access for this build is not published yet (private candidate)."' in source
    # the Store identity: the bundle's own Info.plist through NSBundle, mas only, and only well-formed values
    ident = rs.split("fn store_identity() -> String {")[1].split("\n}\n")[0]
    assert "NSBundle::mainBundle()" in ident and '"CFBundleShortVersionString"' in ident and '"CFBundleVersion"' in ident
    assert "bundle.bundleIdentifier()" in ident and "std::fs" not in ident and "Command" not in ident
    assert '#[cfg(feature = "mas")]\n#[tauri::command]\nfn store_identity() -> String {' in rs
    assert '#[cfg(any(feature = "mas", test))]\nfn store_identity_json(' in rs
    cargo = (SRC / "Cargo.toml").read_text(encoding="utf-8")
    assert '"NSBundle",' in cargo.split("objc2-foundation = {")[1].split("] }")[0]
    html = (UI / "index.html").read_text(encoding="utf-8")
    assert '<p class="sub" id="tagline">' in html and 'id="release-line"' in html and 'id="about-private-note"' in html


def test_the_mas_config_overlay_builds_the_mas_feature_under_its_own_identifier_and_changes_no_security_setting():
    overlay = json.loads((SRC / "tauri.mas.conf.json").read_text(encoding="utf-8"))
    base = _conf()
    assert overlay["identifier"] == base["identifier"] + ".mas"
    assert overlay["build"]["features"] == ["mas"]
    assert "app" not in overlay, "the overlay must not touch windows, CSP or security"
    assert overlay["bundle"]["targets"] == ["app"]
    assert "Docker" not in overlay["bundle"]["longDescription"]


def test_no_privileged_plugin_is_a_dependency_or_is_registered():
    cargo = (SRC / "Cargo.toml").read_text(encoding="utf-8")
    assert not re.search(r"^tauri-plugin-[a-z-]+\s*=", cargo, re.M), "no tauri plugin crate (shell, fs, http, opener, ...)"
    assert 'tauri = { version = "2", features = [] }' in cargo, "no extra tauri features (protocol-asset, devtools, ...)"
    main = MAIN_RS.read_text(encoding="utf-8")
    plugins = re.findall(r"\.plugin\(([\w:]+\(\))\)", main.split("#[cfg(test)]")[0])
    assert plugins == ["guard::plugin()"], plugins
    perms = " ".join(json.loads((SRC / "capabilities" / "default.json").read_text(encoding="utf-8"))["permissions"])
    for word in ("shell", "fs:", "http:", "opener", "dialog", "core:", "process", "updater", "global-shortcut", "clipboard"):
        assert word not in perms, word


def test_the_navigation_guard_is_installed_and_the_page_has_no_links():
    guard = (SRC / "src" / "guard.rs").read_text(encoding="utf-8")
    assert ".on_navigation(" in guard and '"tauri" => url.host_str() == Some("localhost")' in guard
    assert "<a " not in (UI / "index.html").read_text(encoding="utf-8")


def test_the_guard_decides_per_os_and_does_not_allow_about_blank():
    guard = (SRC / "src" / "guard.rs").read_text(encoding="utf-8").split("#[cfg(test)]")[0]
    assert "pub fn navigation_allowed_on(url: &Url, windows: bool)" in guard
    assert '"http" | "https" => windows && url.host_str() == Some("tauri.localhost")' in guard
    assert '"about"' not in guard, "about:blank is refused"
    assert "cfg!(windows)" in guard


def test_posix_signals_are_turned_into_a_graceful_exit_and_the_handler_only_writes():
    main = MAIN_RS.read_text(encoding="utf-8").split("#[cfg(test)]")[0]
    assert "#[cfg(unix)]\nmod signals;" in main and "signals::start(" in main and "handle.exit(0)" in main
    sig = (SRC / "src" / "signals.rs").read_text(encoding="utf-8")
    assert "[libc::SIGTERM, libc::SIGINT, libc::SIGHUP]" in sig and "SIGKILL" not in sig.split("#[cfg(test)]")[0].replace("SIGKILL cannot be handled", "").replace("SIGKILL (and", "")
    cargo = (SRC / "Cargo.toml").read_text(encoding="utf-8")
    assert '[target.\'cfg(unix)\'.dependencies]\nlibc = "0.2"' in cargo       # already there: no new dependency


def test_the_deb_depends_on_the_program_the_launcher_uses_to_open_the_browser():
    """LNX-03: opener.rs hands the loopback URL to `xdg-open` on Linux (outside a snap; SNAP-B1). A minimal Ubuntu install (server image,
    container, some desktop spins) does not have xdg-utils, and the package did not depend on it, so "Start & open" failed with
    "could not open the browser: entity not found" (observed on Ubuntu 24.04 aarch64). The generated Depends (libwebkit2gtk,
    libgtk) comes from Tauri; this pins the one the launcher needs for the opener."""
    opener = (LAUNCHER / "src-tauri" / "src" / "opener.rs").read_text(encoding="utf-8")
    assert '"xdg-open"' in opener, "the Linux opener changed: update this test and the deb depends together"
    depends = _conf()["bundle"]["linux"]["deb"]["depends"]
    assert "xdg-utils" in depends, depends
    assert all(isinstance(d, str) and d for d in depends)


def test_the_model_view_hands_everything_to_the_sidecar_on_stdin_and_never_shows_a_key():
    """UIA-05, now in every build: the Model view and the connections. Each action runs `redevops-sidecar model` (or `config`) as a
    managed process tree with the request (and the credential store's key) on its stdin only; the page sends a key once and gets
    back only whether one is kept."""
    rs = MAIN_RS.read_text(encoding="utf-8")
    run = rs.split("fn run_sidecar_command")[1].split("\n}\n")[0]
    assert "cmd.arg(word)" in run and run.count(".arg(") == 1 and ".args(" not in run and ".env(" not in run
    assert "lifecycle::ManagedChild::spawn(&mut cmd)" in run and "child.send_line(input)" in run
    assert set(re.findall(r'sidecar_action\(app, "([a-z]+)"', rs)) == {"model", "config"}
    action = rs.split("async fn sidecar_action")[1].split("\n}\n")[0]
    assert "credentials_master_key_async(&app).await" in action and "model_config::request_line(req, key.as_ref().ok())" in action
    # a service that started without the key is restarted before an action saves anything it could not see (review F11)
    assert action.index("model_config::keyless_refusal(") < action.index("model_config::request_line(")
    # and it never waits on the Server lock a Start holds while the service gets ready (review N5 on #1187)
    assert ".lock()" not in action and "running_now()" in action
    cfg = (SRC / "src" / "model_config.rs").read_text(encoding="utf-8").split("#[cfg(test)]")[0]
    assert "crate::linked_apps::parse(url)" in cfg                    # the launcher's address rules (security review of #1146, L-3)
    conf = (SRC / "src" / "config_cmd.rs").read_text(encoding="utf-8").split("#[cfg(test)]")[0]
    assert "crate::linked_apps::parse(str_arg(args, \"url\"))" in conf
    for src in (cfg, conf):
        for word in ("Command", "std::env", "std::fs", "println!", "eprintln!"):
            assert word not in src, word
    js = (UI / "app.js").read_text(encoding="utf-8")
    model_js = js.split("// ── Model: the model that answers Sidekick")[1].split("// ── Connections")[0]
    assert 'type: "password"' not in model_js and "innerHTML" not in model_js
    assert '$("model-key").value = ""' in model_js                    # cleared after a save and when the view closes
    assert "key_stored" in model_js and "model-key\").value)" not in model_js
    conn_js = js.split("// ── Connections")[1].split("// ── AI agents")[0]
    assert "innerHTML" not in conn_js and 'type: f.secret === true ? "password" : "text"' in conn_js
    assert "input.value = \"\"" in conn_js                                 # every typed field is cleared after it is sent
    html = (UI / "index.html").read_text(encoding="utf-8")
    assert '<input id="model-key" type="password"' in html and 'autocomplete="off"' in html.split('id="model-key"')[1].split(">")[0]
    assert '<button id="open-model" type="button" class="link" aria-controls="view-model">Model</button>' in html