// ReDevOps Launcher — native shell (Tauri). Holds NO business logic.
//
// NATIVE-FIRST (decision 2026-09-13): the default one-click runs the bundled, frozen Python
// sidecar directly — the whole control plane (missions, connectors/OAuth, proactive intelligence,
// permissions) with NO Docker and NO system Python/Git. Docker is an ADVANCED, opt-in capability
// (the observability combo + rootless membrane), never required to run.
//
// SCAFFOLD — build/test on a machine with the Rust + Tauri toolchain and a GUI (see ../README.md).
//
// MAC APP STORE FLAVOUR (cargo feature `mas`, off by default; docs/release/MAC_APP_STORE.md section 10): the sandboxed
// Store build runs the control plane and CONNECTS to the business apps wherever they already run. Everything that
// drives Docker or `docker compose` is compiled out (`#[cfg(not(feature = "mas"))]` below), and the UI is opened through
// LaunchServices instead of a redirect file (opener.rs `launch_services`). Only such deployment mechanics differ: the
// credential store (src/credentials_key.rs), the Model view (src/model_config.rs), the connected-client Apps view
// (src/linked_apps.rs) and the connections (src/config_cmd.rs) are the same in both flavours. build.rs,
// `generate_handler!` below and the two capability files list the commands.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

#[cfg(all(feature = "mas", not(target_os = "macos")))]
compile_error!("the `mas` feature builds the Mac App Store flavour, which is macOS only");

mod about;
mod capability;
mod config_cmd;
mod credentials_key;
#[cfg(any(feature = "mas", test))]
mod folder_grants;
mod guard;
mod launch;
mod lifecycle;
mod linked_apps;
mod model_config;
mod opener;
#[cfg(target_os = "linux")]
mod portal_folders;
mod sidecar_env;
#[cfg(unix)]
mod signals;

use launch::Running;
use lifecycle::StopOutcome;
#[cfg(not(feature = "mas"))]
use std::collections::HashSet;
use std::process::Command;
use std::sync::{Mutex, MutexGuard};
use tauri::{Manager, State};

/// Tracks the running native control-plane process TREE (bootloader + Python child) plus this launch's
/// secret, so we can open it with a fresh launch code and stop all of it on Stop and on quit. Only a
/// process this launcher spawned and authenticated is ever tracked.
struct Server(Mutex<Option<Running>>);

impl Server {
    /// Poison-tolerant lock (a panicking command must not stop us from cleaning up on exit).
    fn lock(&self) -> MutexGuard<'_, Option<Running>> {
        self.0.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Whether a control plane this launcher started may be running, without waiting: a Start holds the lock across the
    /// wait for the service to be ready (up to launch::READY_TIMEOUT), and an async command must not block on it (review N5).
    /// A held lock counts as running, so a check that depends on it stays on the safe side.
    fn running_now(&self) -> bool {
        match self.0.try_lock() {
            Ok(mut guard) => running_url(&mut guard).is_some(),
            Err(std::sync::TryLockError::Poisoned(p)) => running_url(&mut p.into_inner()).is_some(),
            Err(std::sync::TryLockError::WouldBlock) => true,
        }
    }

    /// Take the tree out of the mutex and stop it (blocking up to the grace period).
    fn stop(&self) -> Option<StopOutcome> {
        let taken = self.lock().take();
        taken.map(|running| running.stop())
    }
}

/// The frozen sidecar binary. Tauri ships it beside the launcher (externalBin); overridable
/// via RDO_SIDECAR for dev.
fn sidecar() -> String {
    if let Ok(p) = std::env::var("RDO_SIDECAR") {
        return p;
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            let name = if cfg!(windows) { "redevops-sidecar.exe" } else { "redevops-sidecar" };
            let cand = dir.join(name);
            if cand.exists() {
                return cand.to_string_lossy().into_owned();
            }
        }
    }
    "redevops-sidecar".to_string()
}

fn run_wait(cmd: &mut Command) -> Result<String, String> {
    lifecycle::hide_console(cmd);
    waited(cmd.output())
}

fn waited(output: std::io::Result<std::process::Output>) -> Result<String, String> {
    match output {
        Ok(out) => {
            let stdout = String::from_utf8_lossy(&out.stdout).to_string();
            let stderr = String::from_utf8_lossy(&out.stderr).to_string();
            if out.status.success() {
                Ok(stdout)
            } else {
                // bootstrap uses a non-zero exit to signal a BLOCKED device — surface both streams.
                Err(format!("exit {}\n{}\n{}", out.status, stdout, stderr))
            }
        }
        Err(e) => Err(format!("failed to launch: {e}")),
    }
}

/// `run_wait`, with one line written on the command's stdin first (then closed). The line is never an argument.
fn run_wait_with_line(cmd: &mut Command, line: &str) -> Result<String, String> {
    use std::io::Write;
    use std::process::Stdio;
    lifecycle::hide_console(cmd);
    cmd.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped());
    let mut child = cmd.spawn().map_err(|e| format!("failed to launch: {e}"))?;
    if let Some(mut stdin) = child.stdin.take() {
        let _ = stdin.write_all(line.as_bytes()); // a report that does not read it still prints; dropping stdin closes it
    }
    waited(child.wait_with_output())
}

// ── Native default (no Docker) ────────────────────────────────────────────────────────

/// One-click: start the control plane natively from the frozen sidecar, authenticate it, and return its
/// plain URL (no launch code). Nothing is opened here; `open_ui` mints a fresh launch code per open.
#[tauri::command]
async fn start_native(app: tauri::AppHandle, server: State<'_, Server>) -> Result<String, String> {
    let already = running_url(&mut server.lock());
    if let Some(url) = already {
        // OUR authenticated child. If it started without the credential store's key (a locked keyring, a cancelled Keychain
        // prompt), this Start reads the key again and hands it over: unlocking and pressing Start & open is enough, no restart.
        // The read runs on its own task, so the window is opened at once and never waits for a keychain prompt.
        if app.state::<KeylessStart>().0.load(std::sync::atomic::Ordering::SeqCst) {
            app.state::<KeylessStart>().set_why(""); // being read again: the home says nothing until that read fails too
            let app = app.clone();
            tauri::async_runtime::spawn(async move {
                let key = credentials_master_key_async(&app).await;
                if let Err(why) = &key {
                    app.state::<KeylessStart>().set_why(why);
                }
                if key.is_ok() {
                    let server = app.state::<Server>();
                    let mut guard = server.lock();
                    if let Some(running) = guard.as_mut() {
                        hand_key_to_keyless(&app, running, &key);
                    }
                }
            });
        }
        return Ok(url);
    }
    // The credential store's key is read before the server lock is taken and off the async runtime: a keyring's unlock prompt
    // may wait for the person, and Stop or quit must not wait for it.
    let key = credentials_master_key_async(&app).await;
    let mut guard = server.lock();
    if let Some(url) = running_url(&mut guard) {
        return Ok(url); // another Start finished first
    }
    // It exited on its own (crash): drop the dead handle (wipes its secret) and start fresh.
    *guard = None;

    // The capability handshake (docs/LOCAL_API_SECURITY.md section 4) replaces the old
    // fixed-port "is something listening" check: the sidecar binds an OS-chosen port, reports it with a one-run secret,
    // on a pipe only this launcher holds, and must pass an HMAC proof before anything trusts or opens
    // it. A stale or foreign listener cannot answer, and cannot make us adopt it.
    // The stdin pipe from ManagedChild::spawn stays open as the exit-on-EOF tether.
    // The sidecar starts from an allowlisted environment, not the session's (src/sidecar_env.rs).
    let mut cmd = sidecar_env::command(sidecar());
    cmd.args(["serve", "--exit-on-stdin-eof"]);
    // Every flavour: the same pipe first carries the master key of the app's encrypted credential store (src/credentials_key.rs) ...
    cmd.arg("--credentials-key-on-stdin");
    // ... and, where the app reads only the folders the person chose (the Mac App Store flavour, src/folder_grants.rs; the strict
    // snap, src/portal_folders.rs), the folders chosen in the Folders view.
    if folders_available() {
        cmd.arg("--folder-grants-on-stdin");
    }
    let mut running = launch::start_sidecar(&mut cmd, launch::READY_TIMEOUT).map_err(|e| e.to_string())?;
    // A key store that cannot be read does not stop the start: the sidecar then runs without a credential store and says so
    // where a credential would be entered. Remembered, so that a key that can be read later is not used by actions whose
    // effect this running service could not see (model_config::keyless_refusal).
    app.state::<KeylessStart>().0.store(key.is_err(), std::sync::atomic::Ordering::SeqCst);
    app.state::<KeylessStart>().set_why(key.as_ref().err().map(String::as_str).unwrap_or(""));
    app.state::<KeyMismatch>().set(&key.as_ref().ok().map(|(k, _)| mismatch_words(k)).unwrap_or_default());
    if let Ok((key, kind)) = &key {
        let _ = running.child.send_line(&key.record_line(*kind));
    }
    if folders_available() {
        let _ = running.child.send_line(&folders_record(&app));
    }
    let url = capability::plain_url(running.port, &running.base_path);
    *guard = Some(running);
    Ok(url)
}

/// A service that started without the credential store's key (KeylessStart) gets it on the same stdin pipe that carried the first
/// key record, once the OS store gives it: the sidecar reads every key record line (packaged/sidecar_main.py) and opens its store
/// with the first key it receives, so a keyring unlocked or a Keychain prompt answered later takes effect without a restart
/// (Linux audit M1, B5-03). True when the key was handed over.
fn hand_key_to_keyless(
    app: &tauri::AppHandle,
    running: &mut Running,
    key: &Result<(credentials_key::MasterKey, credentials_key::StoreKind), String>,
) -> bool {
    let flag = &app.state::<KeylessStart>().0;
    let Ok((key, kind)) = key else { return false };
    if !flag.load(std::sync::atomic::Ordering::SeqCst) || !running.child.is_running() {
        return false;
    }
    let mismatch = mismatch_words(key);
    if running.child.send_line(&key.record_line(*kind)).is_err() {
        return false;
    }
    flag.store(false, std::sync::atomic::Ordering::SeqCst);
    app.state::<KeylessStart>().set_why("");
    app.state::<KeyMismatch>().set(&mismatch);
    true
}

/// The sidecar's words when `key` does not open the saved keys (credentials_key::key_mismatch), else "".
fn mismatch_words(key: &credentials_key::MasterKey) -> String {
    credentials_key::records_dir().and_then(|d| credentials_key::key_mismatch(&d, key)).unwrap_or_default()
}

/// Whether the app's credentials folder holds saved keys (credentials_key::Records::Saved; a folder that cannot be found or read
/// may). The home says "read them once more", and the Model view "a key saved earlier is kept", only then (B8-01 W-C7, N-R3).
fn keys_saved() -> bool {
    credentials_key::records_dir().map_or(true, |d| credentials_key::records_state(&d) == credentials_key::Records::Saved)
}

/// The key the running service was handed does not open its saved keys (another key: the store's item was replaced, or a second
/// key was made): the sidecar keeps its store closed and says so; these are its words, for the home (B8-01 W-N2). "" otherwise.
/// Unlike a keyless start, pressing Start & open again does not change it.
#[derive(Default)]
struct KeyMismatch(std::sync::Mutex<String>);

impl KeyMismatch {
    fn get(&self) -> String {
        self.0.lock().unwrap_or_else(|e| e.into_inner()).clone()
    }

    fn set(&self, words: &str) {
        *self.0.lock().unwrap_or_else(|e| e.into_inner()) = words.to_string();
    }
}

/// The address of the control plane this launcher started, when it still runs (a dead handle is dropped by the caller).
fn running_url(guard: &mut MutexGuard<'_, Option<Running>>) -> Option<String> {
    let running = guard.as_mut()?;
    if running.child.is_running() {
        Some(capability::plain_url(running.port, &running.base_path))
    } else {
        None
    }
}

/// How often the running copy looks for a second copy's request to show its window (credentials_key::SHOW_REQUEST_FILE).
const SHOW_REQUEST_POLL: std::time::Duration = std::time::Duration::from_millis(500);

/// Held for the life of the process: this is the one running copy of the app (credentials_key::instance_lock).
struct InstanceLock(#[allow(dead_code)] std::fs::File);

/// Whether the running control plane was started without the credential store's key, and why (the OS store's words), for the home.
#[derive(Default)]
struct KeylessStart(std::sync::atomic::AtomicBool, std::sync::Mutex<String>);

impl KeylessStart {
    /// Why the running service has no saved keys ("" when it has them, or while they are being read again).
    fn why(&self) -> String {
        if !self.0.load(std::sync::atomic::Ordering::SeqCst) {
            return String::new();
        }
        self.1.lock().unwrap_or_else(|e| e.into_inner()).clone()
    }

    fn set_why(&self, words: &str) {
        *self.1.lock().unwrap_or_else(|e| e.into_inner()) = words.to_string();
    }
}

/// Stop the native control plane: the whole process tree, gracefully first (also called on quit).
#[tauri::command]
async fn stop_native(server: State<'_, Server>) -> Result<String, String> {
    Ok(match server.stop() {
        Some(StopOutcome::Graceful) => "Stopped.".to_string(),
        Some(StopOutcome::Forced) => "Stopped (it did not exit in time and was terminated).".to_string(),
        None => "The control plane was not started by this app.".to_string(),
    })
}

/// Open the control plane in the user's browser and sign that browser in (docs/LOCAL_API_SECURITY.md 4.3). The launcher window
/// stays the control panel; the sidecar origin is never loaded into this webview. Every click re-proves the sidecar (handshake)
/// and opens a new sign-in TRANSACTION: the URL carries only its id (`#tx=`), which is not a secret and may end up in an opener's
/// command line, a system log or the browser's history. The page signs in by committing to a verifier it keeps in memory; the
/// request is approved without a question only when its connection belongs to this OS account (agentic_os/local_peer.py), and
/// otherwise waits for the person in this window (`signin_requests` / `signin_decide`). How the URL reaches the browser: Linux
/// hands the opener the URL itself (SNAP-B1: a confined default browser cannot read a local file); macOS and Windows give it
/// the path of a private redirect page (4.3.1); the Mac App Store flavour hands it to LaunchServices.
///
/// The answer (JSON) says what the OS opener reported, never more: `{"opened":"confirmed"}` when it reported success;
/// otherwise `"started"` (it gave no answer) or `"failed"` with a `detail` (the transaction is then revoked at once), and a
/// `link`: the plain address of the app's page (no secret, no transaction), where a browser asks to be signed in and this window
/// shows the request. With `link_only`, nothing is opened and no transaction is made: `{"opened":"link","link":...}`.
#[tauri::command]
async fn open_ui(app: tauri::AppHandle, server: State<'_, Server>, link_only: Option<bool>) -> Result<String, String> {
    let (port, base_path, secret) = {
        let mut guard = server.lock();
        let alive = guard.as_mut().map(|r| r.child.is_running()).unwrap_or(false);
        match guard.as_ref().filter(|_| alive) {
            Some(r) => r.open_params(),
            None => return Err("The control plane is not running. Press \"Start & open\" first.".to_string()),
        }
    };
    let page = capability::plain_url(port, &base_path) + "/";
    if link_only == Some(true) {
        return Ok(serde_json::json!({ "opened": "link", "detail": "", "link": page }).to_string());
    }
    let key_problem = app.state::<KeylessStart>().why();
    let key_mismatch = app.state::<KeyMismatch>().get();
    let key_saved = if key_problem.is_empty() && key_mismatch.is_empty() {
        true
    } else {
        tauri::async_runtime::spawn_blocking(keys_saved).await.unwrap_or(true)
    };
    let sec = secret.clone();
    let signin = match tauri::async_runtime::spawn_blocking(move || capability::open_signin(port, &sec))
        .await
        .map_err(|e| format!("could not reach the control plane: {e}"))?
    {
        Ok(t) => t,
        Err(e @ capability::OpenError::Untrusted(_)) => {
            // The handshake proof failed: something that does not hold this launch's secret answers on
            // the port. Final for that process: stop it and do not open.
            server.stop();
            return Err(format!(
                "The control plane could not prove its identity ({e}). It was stopped and the browser was not opened."
            ));
        }
        // Transient or unexpected: never stop the user's sidecar for it (docs/LOCAL_API_SECURITY.md 4.7).
        Err(capability::OpenError::Busy) => {
            return Err("The local service is busy. Nothing was opened; try again in a moment.".to_string())
        }
        Err(e) => return Err(format!("Could not prepare the sign-in: {e}. Try again, or Stop and Start.")),
    };
    let url = capability::launch_url(port, &base_path, &signin);
    // Mac App Store flavour: the browser cannot read a file in the app's container; LaunchServices gets the URL.
    #[cfg(feature = "mas")]
    let opened = match open_with_launch_services(&app, url, true) {
        Ok(()) => opener::Opened::Confirmed,
        Err(e) => opener::Opened::Failed(e),
    };
    #[cfg(not(feature = "mas"))]
    let opened = tauri::async_runtime::spawn_blocking(move || open_address(&app, &url, true))
        .await
        .map_err(|e| format!("could not open the browser: {e}"))??;
    // A failed hand-off: no browser will come for this transaction, so nobody else may use it either (a copy of its id may be
    // in a system log); the sidecar also denies every request that already named it. A Started one is on its way to a browser
    // and is left alone. When the revoke itself does not get through, the window says so.
    let mut revoke_failed = false;
    if matches!(opened, opener::Opened::Failed(_)) {
        let r = tauri::async_runtime::spawn_blocking(move || capability::revoke_signin(port, &secret, &signin)).await;
        revoke_failed = !matches!(r, Ok(Ok(_)));
    }
    let unlock = !credentials_key::unlock_does_not_help(&key_problem);
    Ok(open_answer(&opened, &page, revoke_failed, &KeyNote { problem: &key_problem, mismatch: &key_mismatch, saved: key_saved, unlock }))
}

/// What the home says about the running service's saved keys (see `open_answer`).
struct KeyNote<'a> {
    problem: &'a str,
    mismatch: &'a str,
    saved: bool,
    unlock: bool,
}

/// The JSON answer of `open_ui` (see there). `key_problem`: why the running service started without its saved keys (a cancelled,
/// denied or timed-out prompt, a locked keyring), so the home can say so (B8-01 N-L5); "" when it has them. `key_mismatch`: the
/// sidecar's words when the key it was handed does not open its saved keys (B8-01 W-N2); "" otherwise. `key_saved`: whether the
/// credentials folder holds saved keys, so that the home never offers to read keys that do not exist (B8-01 W-C7). `key_unlock`:
/// whether unlocking the store or answering its prompt may help (not for a missing item: credentials_key::unlock_does_not_help,
/// B8-01 N-D4), so that the home adds that step only then. `key_store`:
/// this platform's secret store as a sentence names it (credentials_key::STORE_NAME), so the home names it too (B8-01 N-C2).
fn open_answer(opened: &opener::Opened, link: &str, revoke_failed: bool, key: &KeyNote<'_>) -> String {
    let (state, detail) = match opened {
        opener::Opened::Confirmed => ("confirmed", ""),
        opener::Opened::Started => ("started", ""),
        opener::Opened::Failed(why) => ("failed", why.as_str()),
    };
    let link = if matches!(opened, opener::Opened::Confirmed) { "" } else { link };
    serde_json::json!({ "opened": state, "detail": detail, "link": link, "revoke_failed": revoke_failed, "key_problem": key.problem,
                        "key_mismatch": key.mismatch, "key_saved": key.saved, "key_unlock": key.unlock,
                        "key_store": credentials_key::STORE_NAME })
    .to_string()
}

/// The port and secret of the control plane this launcher started, when it still runs.
fn live_params(server: &State<'_, Server>) -> Option<(u16, String, capability::Secret)> {
    let mut guard = server.lock();
    let alive = guard.as_mut().map(|r| r.child.is_running()).unwrap_or(false);
    guard.as_ref().filter(|_| alive).map(|r| r.open_params())
}

/// How many sign-in requests wait for the person (docs/LOCAL_API_SECURITY.md 4.3): browser pages that could not be signed in
/// by themselves (the connection could not be matched to this OS account, the transaction was used, revoked or expired, or two
/// pages claimed the same one). JSON `{"running":bool,"waiting":n,"contested":bool}`. No codes: the person types the code
/// their own page shows (`signin_decide`).
#[tauri::command]
async fn signin_requests(server: State<'_, Server>) -> Result<String, String> {
    let Some((port, _base, secret)) = live_params(&server) else {
        return Ok(serde_json::json!({ "running": false, "waiting": 0, "contested": false }).to_string());
    };
    match tauri::async_runtime::spawn_blocking(move || capability::signin_requests(port, &secret)).await {
        Ok(Ok(v)) => Ok(serde_json::json!({ "running": true, "waiting": v["waiting"], "contested": v["contested"] }).to_string()),
        Ok(Err(e)) => Err(format!("Could not read the sign-in requests: {e}")),
        Err(e) => Err(format!("Could not read the sign-in requests: {e}")),
    }
}

/// The person's decision: sign in (`approve: true`) the waiting page that shows `code` (as typed), or deny every waiting
/// request (`code: "*"`, `approve: false`). JSON `{"decided": n}`; 0 means no waiting page shows that code.
#[tauri::command]
async fn signin_decide(server: State<'_, Server>, code: String, approve: bool) -> Result<String, String> {
    let Some((port, _base, secret)) = live_params(&server) else {
        return Err("The control plane is not running.".to_string());
    };
    if !(code == "*" && !approve) && capability::normalise_code(&code).is_none() {
        return Err("That is not a sign-in code: a code has six letters and digits, like ABC-DEF.".to_string());
    }
    match tauri::async_runtime::spawn_blocking(move || capability::decide_signin(port, &secret, &code, approve)).await {
        Ok(Ok(n)) => Ok(serde_json::json!({ "decided": n }).to_string()),
        Ok(Err(e)) => Err(format!("Could not record the decision: {e}")),
        Err(e) => Err(format!("Could not record the decision: {e}")),
    }
}

/// Default flavour: hand `url` (a launch URL when `launch`, else a linked app's address) to the user's browser and report
/// what the OS opener said. Linux: the URL itself (`opener::url_opener_command`). macOS and Windows: the path of a private
/// redirect page (`opener::write_redirect` / `write_link_redirect`), deleted after its lifetime, and at once when the
/// opener failed. Blocks for at most `opener::OPENER_WAIT`: call it off the async runtime.
#[cfg(not(feature = "mas"))]
fn open_address(app: &tauri::AppHandle, url: &str, launch: bool) -> Result<opener::Opened, String> {
    if opener::OPENS_URL_DIRECTLY {
        let (prog, args) = opener::url_opener_command(url, launch, opener::in_snap()).map_err(str::to_string)?;
        let mut cmd = Command::new(prog);
        cmd.args(args);
        return Ok(opener::run_opener(cmd, opener::OPENER_WAIT));
    }
    let dir = app
        .path()
        .app_cache_dir()
        .map_err(|e| format!("no per-user cache directory: {e}"))?
        .join("launch");
    let file = if launch { opener::write_redirect(&dir, url) } else { opener::write_link_redirect(&dir, url) }
        .map_err(|e| format!("could not prepare the private page: {}", e.kind()))?;
    opener::remove_after(file.clone(), opener::FILE_LIFETIME);
    let opened = open_in_browser(&file);
    if matches!(opened, opener::Opened::Failed(_)) {
        opener::remove(&file);
    }
    Ok(opened)
}

/// Mac App Store flavour: hand `url` to LaunchServices on the main thread (AppKit) and wait for its answer. `launch`
/// selects the strict check of a control-plane launch URL (loopback, inert characters); otherwise any http(s) URL that
/// src/linked_apps.rs accepted. Called from async commands only (they do not run on the main thread).
#[cfg(feature = "mas")]
fn open_with_launch_services(app: &tauri::AppHandle, url: String, launch: bool) -> Result<(), String> {
    let (tx, rx) = std::sync::mpsc::channel();
    app.run_on_main_thread(move || {
        let r = if launch { opener::launch_services::open_launch_url(&url) } else { opener::launch_services::open_url(&url) };
        let _ = tx.send(r);
    })
    .map_err(|e| format!("could not open the browser: {e}"))?;
    rx.recv_timeout(std::time::Duration::from_secs(10))
        .map_err(|_| "could not open the browser: the system did not answer in time".to_string())?
}

/// Which build this is: `mas` (the Mac App Store flavour: no Docker, the connected-client Apps view) or `default`.
/// The page uses it to choose which Apps view to show.
const FLAVOUR: &str = if cfg!(feature = "mas") { "mas" } else { "default" };

/// The Mac App Store build's window title: the name of its App Store record and bundle (`productName` of
/// tauri.mas.conf.json; App Review Guideline 2.3.8). The overlay may not touch `app.*`, so the title is set at start.
#[cfg(feature = "mas")]
const STORE_WINDOW_TITLE: &str = "rAIls Apps";

#[tauri::command]
fn flavour() -> &'static str {
    FLAVOUR
}

/// The Mac App Store build's identity as its own bundle states it (Info.plist: CFBundleIdentifier, CFBundleShortVersionString,
/// CFBundleVersion). The About record is shared with the default build and names that build's identifier and version; the
/// page shows these values instead. A value that is missing or not of the expected form is left out (JSON `""`).
#[cfg(feature = "mas")]
#[tauri::command]
fn store_identity() -> String {
    use objc2_foundation::{NSBundle, NSString};
    let bundle = NSBundle::mainBundle();
    let key = |k: &str| {
        bundle
            .objectForInfoDictionaryKey(&NSString::from_str(k))
            .and_then(|v| v.downcast::<NSString>().ok())
            .map(|s| s.to_string())
    };
    store_identity_json(bundle.bundleIdentifier().map(|s| s.to_string()), key("CFBundleShortVersionString"), key("CFBundleVersion"))
}

/// `{"bundle_identifier", "version", "build"}`, each value kept only when it has the form Apple requires (a reverse-DNS
/// identifier; one to three period-separated integers), else `""`.
#[cfg(any(feature = "mas", test))]
fn store_identity_json(bundle_identifier: Option<String>, version: Option<String>, build: Option<String>) -> String {
    fn identifier_ok(s: &str) -> bool {
        (1..=100).contains(&s.len()) && s.split('.').count() >= 2
            && s.split('.').all(|p| !p.is_empty() && p.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-'))
    }
    fn version_ok(s: &str) -> bool {
        (1..=3).contains(&s.split('.').count())
            && s.split('.').all(|p| (1..=9).contains(&p.len()) && p.bytes().all(|b| b.is_ascii_digit()))
    }
    let keep = |v: Option<String>, ok: fn(&str) -> bool| v.filter(|s| ok(s)).unwrap_or_default();
    serde_json::json!({
        "bundle_identifier": keep(bundle_identifier, identifier_ok),
        "version": keep(version, version_ok),
        "build": keep(build, version_ok),
    })
    .to_string()
}

/// Warn (never act) about a leftover v0.3.2 sidecar that still serves an unauthenticated API on the old
/// fixed port. Best effort, bounded to 300 ms; None when nothing is found.
#[tauri::command]
async fn legacy_service_warning() -> Option<String> {
    launch::legacy_listener_warning(launch::LEGACY_PORT)
}

#[cfg(not(feature = "mas"))]
/// macOS and Windows: hand the redirect page's PATH to the OS opener and report its answer (`opener::wait_opener`). The argv
/// holds a file path only: no URL, no code, no secret (see opener.rs). Windows only: if the user's default browser is a known
/// Chromium build, spawn it directly with `--no-first-run` instead of going through `cmd /C start`, so a brand-new Windows
/// profile's first-ever Edge launch doesn't let its First Run Experience take over instead of the handed-off page (see
/// opener::windows_chromium). If it cannot be spawned that way, the normal cross-platform opener is used unchanged.
fn open_in_browser(file: &std::path::Path) -> opener::Opened {
    #[cfg(windows)]
    {
        if let Some((exe, args)) = opener::windows_chromium::override_command(file) {
            let mut cmd = Command::new(exe);
            cmd.args(args);
            lifecycle::hide_console(&mut cmd);
            if let Ok(child) = opener::spawn_quiet(&mut cmd) {
                // Here the "opener" is the browser itself: still running after the wait means it is up with the page (a
                // fresh Edge stays running), so that counts as confirmed; an exit with an error is still a failure.
                return match opener::wait_opener(child, opener::OPENER_WAIT) {
                    opener::Opened::Started => opener::Opened::Confirmed,
                    other => other,
                };
            }
        }
    }
    let (prog, args) = opener::opener_command(file);
    let mut cmd = Command::new(prog);
    cmd.args(args);
    lifecycle::hide_console(&mut cmd);
    opener::run_opener(cmd, opener::OPENER_WAIT)
}

/// "Check this device" — device readiness via the FROZEN brain (posture + default LLM). No system Python.
/// Its llm line names the model chosen in the app (Settings › Models, the Model view) and says whether that model's key can be
/// read: so the report gets, on its stdin only, the credential store's key as the Model view's commands do, or the reason the
/// computer's secret store did not give it (model_config::report_line). The key is read off the async runtime, as for the Model view.
#[tauri::command]
async fn device_report(app: tauri::AppHandle) -> Result<String, String> {
    let key = credentials_master_key_async(&app).await;
    let line = model_config::report_line(&key);
    tauri::async_runtime::spawn_blocking(move || {
        run_wait_with_line(sidecar_env::command(sidecar()).args(["bootstrap", "--key-record-on-stdin"]), &line)
    })
    .await
    .map_err(|e| format!("The check failed: {e}"))?
}

// ── Advanced: Docker capability (opt-in; NOT required to run) ───────────────────────────
// Everything from here to the end of the Apps section is compiled out of the Mac App Store flavour (`mas`).

#[cfg(not(feature = "mas"))]
fn bundle_dir() -> String {
    std::env::var("RDO_BUNDLE_DIR").unwrap_or_else(|_| "../sidekick-devops".to_string())
}

#[cfg(not(feature = "mas"))]
/// Whether Docker is present — the UI shows the advanced "local containers" option only if so.
#[tauri::command]
fn docker_available() -> bool {
    Command::new("docker")
        .arg("--version")
        .output()
        .map(|o| o.status.success())
        .unwrap_or(false)
}

#[cfg(not(feature = "mas"))]
/// Advanced: enable the container-backed tiers (observability + rootless membrane).
#[tauri::command]
fn advanced_docker_up() -> Result<String, String> {
    run_wait(Command::new("docker").current_dir(bundle_dir()).args(["compose", "up", "-d"]))
}

#[cfg(not(feature = "mas"))]
#[tauri::command]
fn advanced_docker_down() -> Result<String, String> {
    run_wait(Command::new("docker").current_dir(bundle_dir()).args(["compose", "down"]))
}

#[cfg(not(feature = "mas"))]
/// Advanced: full wipe of the container tier (KEEPS native data). Destructive; the UI confirms.
#[tauri::command]
fn advanced_docker_purge() -> Result<String, String> {
    run_wait(
        Command::new("docker")
            .current_dir(bundle_dir())
            .args(["compose", "down", "-v", "--remove-orphans"]),
    )
}

// ── Apps: checkable business-apps suite (opt-in; needs the docker plug + the bundled CLI) ─────
//
// Wired to deploy/apps/compose.yml's Compose profiles (one per domain suite; see that file's own
// "PROFILES" header comment and tests/test_apps_compose_profiles.py for the invariant this relies on).
// `docker_available()` above already gates whether the UI shows this section at all - the same bundled
// `docker` binary serves both the pre-existing sidekick-devops buttons and this one.

#[cfg(not(feature = "mas"))]
/// Static listing for the Apps screen's checkboxes: one per domain suite of deploy/apps/compose.yml (the public
/// `rails-suite-<suite>` images). "Tested against" names the apps each suite serves (agentic_os/suites.py).
#[derive(serde::Serialize)]
struct InstallableApp {
    profile: &'static str,
    label: &'static str,
    tested_against: &'static [&'static str],
}

#[cfg(not(feature = "mas"))]
const INSTALLABLE_APPS: &[InstallableApp] = &[
    InstallableApp {
        profile: "revenue",
        label: "Revenue — CRM, outreach and market radar over ERPNext, Twenty, Listmonk, changedetection and Postiz",
        tested_against: &["apps/agentic-crm", "apps/outreach-engine", "apps/market-radar", "apps/growth-assistant"],
    },
    InstallableApp {
        profile: "intelligence",
        label: "Intelligence — control tower and growth over Metabase, Umami and changedetection",
        tested_against: &["apps/control-tower", "apps/growth-engine", "apps/market-radar"],
    },
    InstallableApp {
        profile: "content",
        label: "Content — social autopilot over Postiz",
        tested_against: &["apps/social-autopilot", "apps/growth-assistant"],
    },
    InstallableApp {
        profile: "finance",
        label: "Finance — billing and books over Lago and ERPNext",
        tested_against: &["apps/billing", "apps/books"],
    },
    InstallableApp {
        profile: "customer-success",
        label: "Customer Success — support, guide and lifecycle over Chatwoot and Listmonk",
        tested_against: &["apps/support", "apps/guide", "apps/lifecycle"],
    },
    InstallableApp {
        profile: "security-compliance",
        label: "Security & Compliance — compliance, privacy and edge sentinel",
        tested_against: &["apps/compliance", "apps/agentic-privacy", "apps/edge-sentinel"],
    },
];

#[cfg(not(feature = "mas"))]
fn agent_service_name(profile: &str) -> &'static str {
    match profile {
        "revenue" => "suite-revenue",
        "intelligence" => "suite-intelligence",
        "content" => "suite-content",
        "finance" => "suite-finance",
        "customer-success" => "suite-customer-success",
        "security-compliance" => "suite-security-compliance",
        _ => "",
    }
}

// ── External agents ────────────────────────────────────────────────────────────────────
// Every rule lives in the frozen sidecar's own `agent` command (agentic_os/local_agents.py): a credential per agent,
// read-only grants by default, an expiry. The default build writes the token only to a 0600 file and never prints it; the
// Mac App Store build writes no file (no other app may read this app's container) and prints the token once, inside the
// client settings that the launcher's page shows once and keeps nowhere. The launcher validates what it passes on and
// returns the sidecar's JSON unchanged; it cannot widen the grants, and it stores and logs no token.
const AGENT_CLIENTS: &[&str] = &["generic", "gemini-cli", "claude-desktop", "claude-code", "cursor", "local-model"];

fn agent_name_ok(name: &str) -> bool {
    let n = name.trim();
    !n.is_empty() && n.chars().count() <= 64 && !n.starts_with('-') && !n.chars().any(|c| c.is_control())
}

fn agent_id_ok(id: &str) -> bool {
    !id.is_empty() && id.len() <= 64 && !id.starts_with('-') && id.chars().all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-')
}

#[tauri::command]
fn agents_list() -> Result<String, String> {
    run_wait(sidecar_env::command(sidecar()).args(["agent", "list"]))
}

#[tauri::command]
fn agents_connect(name: String, client: String) -> Result<String, String> {
    if !agent_name_ok(&name) {
        return Err("Give the agent a name of 1 to 64 characters that does not start with '-'.".to_string());
    }
    if !AGENT_CLIENTS.contains(&client.as_str()) {
        return Err("Unknown client type.".to_string());
    }
    run_wait(
        sidecar_env::command(sidecar())
            .args(["agent", "connect"])
            .arg(format!("--name={}", name.trim()))
            .arg(format!("--client={client}")),
    )
}

#[tauri::command]
fn agents_disconnect(id: String) -> Result<String, String> {
    if !agent_id_ok(&id) {
        return Err("Not an agent id.".to_string());
    }
    run_wait(sidecar_env::command(sidecar()).args(["agent", "disconnect", &id]))
}

#[cfg(not(feature = "mas"))]
/// The Apps screen's checkboxes and whether this build can act on them: `{"apps": [...], "unavailable": ""}`, or with
/// `unavailable` set to the reason in plain words (the page then shows it and keeps Apply disabled).
#[tauri::command]
fn list_installable_apps() -> Result<String, String> {
    let unavailable = match apps_here() {
        AppsHere::Ready(_) => "",
        AppsHere::Unavailable(why) => why,
    };
    serde_json::to_string(&serde_json::json!({ "apps": INSTALLABLE_APPS, "unavailable": unavailable })).map_err(|e| e.to_string())
}

#[cfg(not(feature = "mas"))]
/// Whether this build can start the business apps itself (Linux audit M2, B4-04).
#[derive(Debug, PartialEq)]
enum AppsHere {
    /// The compose file to use.
    Ready(String),
    /// Why not, in words for the person who uses the app (never a variable name or a build detail).
    Unavailable(&'static str),
}

#[cfg(not(feature = "mas"))]
/// The deb, the AppImage, the DMG and the Windows installers do not carry the suite's compose project (only the snap stages
/// it, as $SNAP/apps/compose.yml), and the community suite is started with `./suite.sh up` in a terminal there.
const APPS_NOT_IN_THIS_BUILD: &str = "This version of the app does not start the business apps itself. To run them, start the \
     community suite with Docker in a terminal, as described under Suite services below; this window then shows their status and \
     opens them.";

#[cfg(not(feature = "mas"))]
/// The snap stages the compose project, but its Docker access (the `docker` interface) needs a Snap Store grant before anyone
/// can connect it.
const APPS_SNAP_WITHOUT_DOCKER: &str = "This snap cannot start the business apps: it needs permission to use Docker, and that \
     permission is not connected for this app. Start the community suite with Docker in a terminal instead, as described under \
     Suite services below; this window then shows their status and opens them.";

#[cfg(not(feature = "mas"))]
/// `apps_here` from its inputs: the developer override (RDO_APPS_COMPOSE), the snap's directory ($SNAP) and whether the snap's
/// `docker` interface is connected (asked only inside the snap).
fn apps_here_from(dev_compose: Option<String>, snap: Option<String>, docker_connected: &dyn Fn() -> bool) -> AppsHere {
    if let Some(p) = dev_compose.filter(|p| !p.is_empty()) {
        return AppsHere::Ready(p);
    }
    match snap.filter(|s| !s.is_empty()) {
        Some(snap) if docker_connected() => AppsHere::Ready(format!("{snap}/apps/compose.yml")),
        Some(_) => AppsHere::Unavailable(APPS_SNAP_WITHOUT_DOCKER),
        None => AppsHere::Unavailable(APPS_NOT_IN_THIS_BUILD),
    }
}

#[cfg(not(feature = "mas"))]
/// `$SNAP`, but only when this launcher is the railsapps snap: a deb or AppImage started from a terminal inside another snap
/// (the VS Code snap, for one) inherits that snap's `SNAP`, which says nothing about this app.
fn own_snap_from(snap: Option<String>, snap_name: Option<String>) -> Option<String> {
    snap.filter(|_| snap_name.as_deref() == Some("railsapps"))
}

#[cfg(not(feature = "mas"))]
fn apps_here() -> AppsHere {
    let snap = own_snap_from(std::env::var("SNAP").ok(), std::env::var("SNAP_NAME").ok());
    apps_here_from(std::env::var("RDO_APPS_COMPOSE").ok(), snap, &|| {
        // snapd's own answer, by absolute path; any failure counts as not connected
        Command::new("/usr/bin/snapctl")
            .args(["is-connected", "docker"])
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .status()
            .is_ok_and(|s| s.success())
    })
}

#[cfg(not(feature = "mas"))]
/// The compose file staged inside the snap ($SNAP/apps/compose.yml; RDO_APPS_COMPOSE overrides it for development), or the
/// reason this build cannot start the apps, in plain words (`AppsHere`).
fn apps_compose_path() -> Result<String, String> {
    match apps_here() {
        AppsHere::Ready(p) => Ok(p),
        AppsHere::Unavailable(why) => Err(why.to_string()),
    }
}

#[cfg(not(feature = "mas"))]
/// How the Apps screen fills a required `.env` key that is missing or empty.
#[derive(Clone, Copy)]
enum EnvFill {
    /// A fixed value: the profile. `development` = a local trial; `production` also needs durable stores for every
    /// agent, which this screen does not provision. The agent images refuse to start with no profile (exit 64).
    Fixed(&'static str),
    /// 32 random bytes, hex.
    Secret,
    /// `operator:<32 random bytes, hex>`, the format of the operator sign-in (OUTREACH_BASIC_AUTH).
    OperatorLogin,
}

#[cfg(not(feature = "mas"))]
/// Every key deploy/apps/compose.yml refuses to render without (`${KEY:?...}`), even for a plain `ps`. There is no
/// terminal here for `./suite.sh up`, so the launcher generates them, once, the way `bundle-passwords.sh` does.
/// `tests/test_apps_compose_profiles.py` checks this list against the compose file.
const APPS_REQUIRED_ENV: &[(&str, EnvFill)] = &[
    ("AGENTIC_OS_PROFILE", EnvFill::Fixed("development")),
    ("AGENTIC_OS_APPROVAL_SECRET", EnvFill::Secret),
    ("AGENTIC_OS_CONTROL_TOKEN", EnvFill::Secret),
    ("TWENTY_APP_SECRET", EnvFill::Secret),
    ("TWENTY_DB_PASSWORD", EnvFill::Secret),
    ("METABASE_DB_PASSWORD", EnvFill::Secret),
    ("POSTIZ_JWT_SECRET", EnvFill::Secret),
    ("POSTIZ_DB_PASSWORD", EnvFill::Secret),
    ("ERPNEXT_DB_ROOT_PASSWORD", EnvFill::Secret),
    ("ERPNEXT_ADMIN_PASSWORD", EnvFill::Secret),
    ("CHATWOOT_DB_PASSWORD", EnvFill::Secret),
    ("CHATWOOT_SECRET_KEY_BASE", EnvFill::Secret),
    ("LAGO_DB_PASSWORD", EnvFill::Secret),
    ("LAGO_SECRET_KEY_BASE", EnvFill::Secret),
    ("LAGO_ENCRYPTION_PRIMARY_KEY", EnvFill::Secret),
    ("LAGO_ENCRYPTION_DETERMINISTIC_KEY", EnvFill::Secret),
    ("LAGO_ENCRYPTION_KEY_DERIVATION_SALT", EnvFill::Secret),
    ("LISTMONK_DB_PASSWORD", EnvFill::Secret),
    ("LISTMONK_ADMIN_PASSWORD", EnvFill::Secret),
    ("UMAMI_DB_PASSWORD", EnvFill::Secret),
    ("UMAMI_APP_SECRET", EnvFill::Secret),
    ("OUTREACH_BASIC_AUTH", EnvFill::OperatorLogin),
];

#[cfg(not(feature = "mas"))]
/// The value of a `KEY=` line (unquoted, inline ` #` comment dropped), or None for any other line.
fn env_value<'a>(line: &'a str, key: &str) -> Option<&'a str> {
    let v = line.trim_start().strip_prefix(key)?.strip_prefix('=')?;
    Some(v.split(" #").next().unwrap_or("").trim().trim_matches(|c| c == '"' || c == '\''))
}

#[cfg(not(feature = "mas"))]
/// `Some(updated .env)` when any required key's effective (last) value is missing or empty, `None` when every one is
/// set (nothing is written). Empty lines are filled in place, missing keys appended; a value already set is never
/// changed, so a second call changes nothing. An `.env` written by an earlier launcher had only two of these.
fn env_with_required(env: &str, secret: &mut dyn FnMut() -> String) -> Option<String> {
    let mut lines: Vec<String> = env.lines().map(str::to_string).collect();
    let mut appended = Vec::new();
    for (key, fill) in APPS_REQUIRED_ENV {
        if matches!(lines.iter().filter_map(|l| env_value(l, key)).last(), Some(v) if !v.is_empty()) {
            continue;
        }
        let value = match fill {
            EnvFill::Fixed(v) => (*v).to_string(),
            EnvFill::Secret => secret(),
            EnvFill::OperatorLogin => format!("operator:{}", secret()),
        };
        let mut filled = false;
        for l in lines.iter_mut() {
            if env_value(l, key) == Some("") {
                *l = format!("{key}={value}");
                filled = true;
            }
        }
        if !filled {
            appended.push(format!("{key}={value}"));
        }
    }
    let changed = !appended.is_empty() || lines.iter().zip(env.lines()).any(|(a, b)| a != b);
    if !changed {
        return None;
    }
    if !appended.is_empty() {
        lines.push("# added by the launcher: compose.yml does not render without these".to_string());
        lines.extend(appended);
    }
    Some(lines.join("\n") + "\n")
}

#[cfg(not(feature = "mas"))]
fn random_hex() -> String {
    let mut b = [0u8; 32];
    getrandom::fill(&mut b).expect("system randomness");
    b.iter().map(|x| format!("{x:02x}")).collect()
}

#[cfg(not(feature = "mas"))]
/// Write the Apps `.env` readable by its owner only: it holds the generated secrets.
fn write_private(path: &std::path::Path, text: &str) -> Result<(), String> {
    std::fs::write(path, text).map_err(|e| e.to_string())?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600)).map_err(|e| e.to_string())?;
    }
    Ok(())
}

#[cfg(not(feature = "mas"))]
/// Docker's own refusals (SNAP-m3) are written for developers. Put the remedy first, in plain words, and keep what Docker
/// said underneath for anyone who needs it. Inside the snap, Docker access needs both the snap's docker permission and
/// the user's membership of the host's docker group, so both are named. Anything not recognised is left as it is.
fn with_docker_hint(err: String, in_snap: bool) -> String {
    let l = err.to_ascii_lowercase();
    let remedy = if l.contains("permission denied") && (l.contains("docker.sock") || l.contains("docker daemon") || l.contains("docker api")) {
        if in_snap {
            "Docker refused this app. Connect the app's Docker permission (sudo snap connect railsapps:docker), make sure your \
             user is in the docker group (sudo usermod -aG docker $USER), then sign out and back in and try again."
        } else {
            "Docker refused access. Add your user to the docker group (sudo usermod -aG docker $USER), then sign out and \
             back in and try again."
        }
    } else if l.contains("cannot connect to the docker daemon")
        || l.contains("is the docker daemon running")
        || (l.contains("failed to connect to the docker api") && l.contains("daemon is running"))
    {
        "Docker is not running on this computer. Start it (sudo systemctl start docker, or start Docker Desktop) and try again."
    } else if l.contains("is too old") && l.contains("minimum supported api version") {
        if in_snap {
            "Your Docker is newer than this app's Docker client can talk to. Update this app (sudo snap refresh railsapps) and \
             try again."
        } else {
            "Your Docker is newer than the docker command on this computer can talk to. Update the docker command and try again."
        }
    } else if l.contains("is too new") && l.contains("maximum supported api version") {
        "Your Docker is too old for this app. Update Docker on this computer and try again."
    } else {
        return err;
    };
    format!("{remedy}\n\nWhat Docker said: {err}")
}

#[cfg(not(feature = "mas"))]
/// A failed image pull reads as a bare "denied" / "unauthorized" from the registry. The suite and Projects images are
/// public, so a refusal means the version named in the `.env` (SUITE_VERSION) is not published, or the Docker client
/// sends a stored login that the registry no longer accepts (GHCR refuses an anonymous-readable pull with a bad
/// credential). Say both instead of leaving the user to guess. Inside the snap the bundled Docker client keeps its own
/// login (under the snap's home), so the stored login to remove is that one. A docker socket "permission denied" is a
/// different problem and is left as it is.
fn with_registry_hint(err: String, in_snap: bool) -> String {
    let l = err.to_ascii_lowercase();
    let pull_refused = l.contains("unauthorized")
        || l.contains("403 forbidden")
        || l.contains("no basic auth credentials")
        || (l.contains("denied") && !l.contains("permission denied"));
    if !pull_refused {
        return err;
    }
    let how = if in_snap {
        "remove the app's own stored login: snap run --shell railsapps -c 'docker logout ghcr.io' (a login outside the app is not used by it)"
    } else {
        "run `docker logout ghcr.io`"
    };
    format!("{err}\nThe suite images are public and need no account. Check that SUITE_VERSION in the Apps .env names a published version; if it does, {how} and apply again.")
}

#[cfg(not(feature = "mas"))]
/// A writable `.env` for deploy/apps/compose.yml in $SNAP_USER_COMMON (writable, kept across snap revisions). The
/// staged `.env.example` is the template; every key in `APPS_REQUIRED_ENV` is filled in once (see
/// `env_with_required`), on first use and again for an `.env` written by an earlier launcher that lacks some.
fn apps_env_file() -> Result<String, String> {
    let common = std::env::var("SNAP_USER_COMMON").map_err(|_| "SNAP_USER_COMMON is not set".to_string())?;
    let env_path = std::path::Path::new(&common).join("apps").join(".env");
    let current = if env_path.exists() {
        std::fs::read_to_string(&env_path).map_err(|e| e.to_string())?
    } else {
        let snap = std::env::var("SNAP").map_err(|_| "SNAP is not set".to_string())?;
        let example = std::fs::read_to_string(format!("{snap}/apps/.env.example")).map_err(|e| e.to_string())?;
        if let Some(parent) = env_path.parent() {
            std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
        }
        let text = env_with_required(&example, &mut random_hex).unwrap_or(example);
        write_private(&env_path, &text)?;
        return Ok(env_path.to_string_lossy().into_owned());
    };
    if let Some(updated) = env_with_required(&current, &mut random_hex) {
        write_private(&env_path, &updated)?;
    }
    Ok(env_path.to_string_lossy().into_owned())
}

#[cfg(not(feature = "mas"))]
/// The `docker compose` plugin binary is not discovered as a `docker` subcommand inside the snap's confinement
/// (the CLI's plugin search paths do not include $SNAP's own - confirmed by reproducing the exact failure in a
/// real confined run: `docker compose ...` fails with "unknown shorthand flag: 'f' in -f" because `compose`
/// itself is never recognised as a subcommand). Invoke the bundled plugin binary directly instead - it accepts
/// identical arguments. In dev (no SNAP), fall back to the ordinary `docker compose` dispatch.
fn compose_cli() -> (String, Vec<String>) {
    if let Ok(snap) = std::env::var("SNAP") {
        (format!("{snap}/usr/libexec/docker/cli-plugins/docker-compose"), vec![])
    } else {
        ("docker".to_string(), vec!["compose".to_string()])
    }
}

#[cfg(not(feature = "mas"))]
/// The (program, base-args) every apps-compose invocation starts from: the compose dispatch (see
/// `compose_cli`), `--env-file` (see `apps_env_file`) and `-f <compose file>`. Every caller appends its own
/// subcommand after this.
fn apps_compose_base() -> Result<(String, Vec<String>), String> {
    let compose = apps_compose_path()?;
    let env_file = apps_env_file()?;
    let (prog, lead) = compose_cli();
    let mut args = lead;
    args.extend(["--env-file".to_string(), env_file, "-f".to_string(), compose]);
    Ok((prog, args))
}

#[cfg(not(feature = "mas"))]
/// Which profiles are currently up, decided by whether each profile's own domain-agent service is running
/// (not its shared OSS cores, which may be running for a different, still-active profile).
#[tauri::command]
fn apps_status() -> Result<String, String> {
    let (prog, mut args) = apps_compose_base()?;
    args.extend(["ps".to_string(), "--services".to_string(), "--status".to_string(), "running".to_string()]);
    let out = run_wait(Command::new(&prog).args(&args)).map_err(|e| with_docker_hint(e, std::env::var_os("SNAP").is_some()))?;
    let running: HashSet<&str> = out.lines().map(str::trim).filter(|l| !l.is_empty()).collect();
    let active: Vec<&str> = INSTALLABLE_APPS
        .iter()
        .filter(|a| running.contains(agent_service_name(a.profile)))
        .map(|a| a.profile)
        .collect();
    serde_json::to_string(&active).map_err(|e| e.to_string())
}

#[cfg(not(feature = "mas"))]
/// Apply the checked set: `docker compose --profile <each selected> up -d` brings up every selected
/// profile's full dependency set (never a profile that wasn't selected); then, for anything that was
/// running before and is no longer selected, stop (not remove) just that agent's own container. Shared
/// OSS cores (e.g. Metabase, used by both `intelligence` and `finance`) are deliberately left running
/// rather than guessed at - a full teardown of an app's data is a separate, future destructive action
/// with its own confirmation, not folded into this one.
#[tauri::command]
fn apply_selected_apps(profiles: Vec<String>) -> Result<String, String> {
    let known: Vec<&str> = INSTALLABLE_APPS.iter().map(|a| a.profile).collect();
    for p in &profiles {
        if !known.contains(&p.as_str()) {
            return Err(format!("unknown app profile: {p}"));
        }
    }
    let currently: Vec<String> = serde_json::from_str(&apps_status()?).map_err(|e| e.to_string())?;

    let mut up_out = String::new();
    if !profiles.is_empty() {
        let (prog, mut up_args) = apps_compose_base()?;
        for p in &profiles {
            up_args.push("--profile".into());
            up_args.push(p.clone());
        }
        up_args.push("up".into());
        up_args.push("-d".into());
        let in_snap = std::env::var_os("SNAP").is_some();
        up_out = run_wait(Command::new(&prog).args(&up_args)).map_err(|e| with_docker_hint(with_registry_hint(e, in_snap), in_snap))?;
    }

    let mut stop_out = String::new();
    for p in &currently {
        if !profiles.contains(p) {
            let svc = agent_service_name(p);
            if !svc.is_empty() {
                let (prog, mut stop_args) = apps_compose_base()?;
                stop_args.extend(["stop".to_string(), svc.to_string()]);
                stop_out += &run_wait(Command::new(&prog).args(&stop_args)).map_err(|e| with_docker_hint(e, std::env::var_os("SNAP").is_some()))?;
            }
        }
    }
    Ok(format!("{up_out}{stop_out}"))
}

// ── Apps, every flavour: status and links of the suite's services (src/linked_apps.rs) ────────────
// The services the per-installation configuration lists (the imported suite manifest, or linked by hand; the page gets them
// through `config_action`): each one's own health path is read here, and an address opens in the browser. Neither flavour
// starts or stops the suite.

/// Probe the linked suite services the sidecar's configuration reports (at most linked_apps::MAX_PROBED_URLS; each address
/// is parsed again), each at the health path its manifest names (`health`, in the same order; checked in linked_apps).
#[tauri::command]
async fn linked_urls_status(urls: Vec<String>, health: Option<Vec<String>>) -> Result<String, String> {
    let health = health.unwrap_or_default();
    tauri::async_runtime::spawn_blocking(move || linked_apps::urls_status_json(&urls, &health))
        .await
        .map_err(|e| format!("the check failed: {e}"))?
}

/// Open a linked suite service's address (from the sidecar's configuration) in the user's browser, parsed again here.
/// `"confirmed"` when the OS opener reported success, `"started"` when it gave no answer; an error when it failed (the error
/// names the address, which carries no credential, so the person can open it by hand).
#[tauri::command]
async fn linked_url_open(app: tauri::AppHandle, url: String) -> Result<String, String> {
    let url = linked_apps::parse(&url).map_err(str::to_string)?.url();
    open_link(app, url).await
}

/// Mac App Store flavour: LaunchServices gets the address.
#[cfg(feature = "mas")]
async fn open_link(app: tauri::AppHandle, url: String) -> Result<String, String> {
    open_with_launch_services(&app, url, false).map(|()| "confirmed".to_string())
}

/// Default flavour: as for the UI (`open_address`): the address itself on Linux, the path of a private redirect page on macOS
/// and Windows.
#[cfg(not(feature = "mas"))]
async fn open_link(app: tauri::AppHandle, url: String) -> Result<String, String> {
    let shown = url.clone();
    let opened = tauri::async_runtime::spawn_blocking(move || open_address(&app, &url, false))
        .await
        .map_err(|e| format!("could not open the browser: {e}"))??;
    match opened {
        opener::Opened::Confirmed => Ok("confirmed".to_string()),
        opener::Opened::Started => Ok("started".to_string()),
        opener::Opened::Failed(why) => Err(format!("your browser could not be opened: {why}. Open {shown} in your browser yourself.")),
    }
}

// ── Credentials, every flavour: the master key of the app's encrypted credential store (src/credentials_key.rs) ──
// Kept in this computer's own secret store (Keychain, Credential Manager, Secret Service; a private key file only on Linux
// without a Secret Service); read once per run and handed to the sidecar on its stdin only (start_native, the model and
// config commands), never to the page.

fn credentials_master_key(app: &tauri::AppHandle) -> Result<(credentials_key::MasterKey, credentials_key::StoreKind), String> {
    let dir = app.path().app_data_dir().map_err(|e| format!("no per-user data directory: {e}"))?;
    app.state::<credentials_key::Cache>().get_or(|| credentials_key::obtain_for_platform(&dir))
}

/// How long a Start or an action waits for the OS store: a keyring's unlock prompt waits up to 120 s for the person.
const KEY_WAIT: std::time::Duration = std::time::Duration::from_secs(150);

/// The master key, read on a thread of its own (never on the async runtime, never under a lock of this app), waited for at
/// most KEY_WAIT. A store that does not answer in time is reported in words; the read goes on, and a later action uses it.
async fn credentials_master_key_async(app: &tauri::AppHandle) -> Result<(credentials_key::MasterKey, credentials_key::StoreKind), String> {
    let handle = app.clone();
    let (tx, rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let _ = tx.send(credentials_master_key(&handle));
    });
    tauri::async_runtime::spawn_blocking(move || rx.recv_timeout(KEY_WAIT))
        .await
        .map_err(|e| format!("The credential key could not be read: {e}"))?
        .unwrap_or_else(|_| Err(credentials_key::KEY_TIMEOUT.to_string()))
}

// ── Model, every flavour: the model that answers Sidekick (src/model_config.rs) ─────────────────────────────────────
// Each action runs the sidecar's `model` command with one JSON request on its stdin (the person's checked input and the
// credential store's key); its one-line JSON answer goes to the page. No argument carries anything but the word `model`
// (or `config`, for the connections: src/config_cmd.rs).

/// Run `redevops-sidecar <word>` as a managed process tree, write the one request line on its stdin, and return what it
/// prints (bounded wait; the whole tree is stopped afterwards, and at once when it does not answer in time).
fn run_sidecar_command(word: &'static str, input: &str) -> Result<String, String> {
    use std::io::Read;
    use std::process::Stdio;
    let mut cmd = sidecar_env::command(sidecar());
    cmd.arg(word).stdout(Stdio::piped()).stderr(Stdio::null());
    let mut child = lifecycle::ManagedChild::spawn(&mut cmd).map_err(|e| format!("The app's service could not be started: {}.", e.kind()))?;
    if child.send_line(input).is_err() {
        child.stop(std::time::Duration::from_secs(2));
        return Err("The app's service did not take the request.".to_string());
    }
    let Some(stdout) = child.take_stdout() else {
        child.stop(std::time::Duration::from_secs(2));
        return Err("The app's service gave no answer.".to_string());
    };
    let (tx, rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let mut buf = Vec::new();
        let r = stdout.take(1024 * 1024).read_to_end(&mut buf).map(|_| buf);
        let _ = tx.send(r);
    });
    // a Test waits for the model (20 s at most in the sidecar), a Connect for the app's own check (15 s); the command's own
    // start adds a few seconds
    let got = rx.recv_timeout(std::time::Duration::from_secs(60));
    child.stop(std::time::Duration::from_secs(2));
    match got {
        Ok(Ok(buf)) => Ok(String::from_utf8_lossy(&buf).into_owned()),
        _ => Err("The app's service did not answer in time.".to_string()),
    }
}

/// The request line with the store key (when the OS store gives it) and its problem in words otherwise, for `word`'s command.
async fn sidecar_action(
    app: tauri::AppHandle,
    word: &'static str,
    req: serde_json::Map<String, serde_json::Value>,
) -> Result<(String, Option<String>), String> {
    let key = credentials_master_key_async(&app).await;
    let op = req.get("op").and_then(serde_json::Value::as_str).unwrap_or("").to_string();
    // a service that started keyless gets the key now that it can be read (never waiting on a Start that holds the lock)
    if key.is_ok() && app.state::<KeylessStart>().0.load(std::sync::atomic::Ordering::SeqCst) {
        if let Ok(mut guard) = app.state::<Server>().0.try_lock() {
            if let Some(running) = guard.as_mut() {
                hand_key_to_keyless(&app, running, &key);
            }
        }
    }
    let started_keyless = app.state::<KeylessStart>().0.load(std::sync::atomic::Ordering::SeqCst);
    let running = app.state::<Server>().running_now();
    if let Some(words) = model_config::keyless_refusal(started_keyless && running, key.is_ok(), &op) {
        return Err(words.to_string());
    }
    let line = model_config::request_line(req, key.as_ref().ok());
    let problem = key.err();
    let out = tauri::async_runtime::spawn_blocking(move || run_sidecar_command(word, &line))
        .await
        .map_err(|e| format!("The action failed: {e}"))??;
    Ok((out, problem))
}

/// One Model action, run off the async runtime.
async fn model_action(app: tauri::AppHandle, req: serde_json::Map<String, serde_json::Value>) -> Result<String, String> {
    let (out, problem) = sidecar_action(app, "model", req).await?;
    // with the store's key unread, whether the app's folder holds saved keys: the Model view claims a saved key only then (B8-01 N-R3)
    let saved = match problem {
        Some(_) => Some(tauri::async_runtime::spawn_blocking(keys_saved).await.unwrap_or(true)),
        None => None,
    };
    model_config::answer_saved(&out, problem.as_deref(), saved)
}

#[tauri::command]
async fn model_status(app: tauri::AppHandle) -> Result<String, String> {
    model_action(app, model_config::simple("status")).await
}

/// Look for a model server on this computer (loopback only, the common ports; found only when /v1/models lists a model).
#[tauri::command]
async fn model_detect(app: tauri::AppHandle) -> Result<String, String> {
    model_action(app, model_config::simple("detect")).await
}

/// The models an OpenAI-compatible server offers: at a typed address (a typed key is used once, not kept) or at an allowed one.
#[tauri::command]
async fn model_list(
    app: tauri::AppHandle,
    url: String,
    key: String,
    id: String,
    allow_external: Option<bool>,
) -> Result<String, String> {
    let req = model_config::list_models(&url, &key, &id, allow_external == Some(true))?;
    model_action(app, req).await
}

#[tauri::command]
async fn model_use_local(
    app: tauri::AppHandle,
    url: String,
    model: String,
    categories: Vec<String>,
    roles: Option<Vec<String>>,
    save_anyway: Option<bool>,
) -> Result<String, String> {
    let req = model_config::use_local(&url, &model, &categories, roles.as_deref(), save_anyway == Some(true))?;
    model_action(app, req).await
}

/// An OpenAI-compatible server at an address: the key goes to the sidecar's credential store and is never returned.
#[tauri::command]
async fn model_set_remote(
    app: tauri::AppHandle,
    url: String,
    model: String,
    key: String,
    categories: Vec<String>,
    allow_external: bool,
    roles: Option<Vec<String>>,
    save_anyway: Option<bool>,
) -> Result<String, String> {
    let req = model_config::set_remote(&url, &model, &key, &categories, allow_external, roles.as_deref(), save_anyway == Some(true))?;
    model_action(app, req).await
}

/// One minimal real request to an allowed model; the answer says in words whether it replied.
#[tauri::command]
async fn model_test(app: tauri::AppHandle, id: String) -> Result<String, String> {
    let req = model_config::with_id("test", &id)?;
    model_action(app, req).await
}

#[tauri::command]
async fn model_remove(app: tauri::AppHandle, id: String) -> Result<String, String> {
    let req = model_config::with_id("revoke", &id)?;
    model_action(app, req).await
}

// ── Connections, every flavour: apps, linked suite services, the suite manifest (src/config_cmd.rs) ────────────────

/// One configuration action (`op` with its arguments, checked in config_cmd::request) through the sidecar's `config` command.
#[tauri::command]
async fn config_action(app: tauri::AppHandle, op: String, args: serde_json::Value) -> Result<String, String> {
    // import_manifest carries the texts of the files the person chose in the page's file chooser, never a path
    let req = config_cmd::request(&op, &args)?;
    let (out, problem) = sidecar_action(app, "config", req).await?;
    Ok(config_cmd::answer(&out, problem.as_deref()))
}

// ── Folders: the folders a confined build may read, chosen by the person ────────────────────────────────────────
// Mac App Store flavour (src/folder_grants.rs): the system's open panel; the launcher keeps a security-scoped bookmark per folder in the
// container and holds the access; the sidecar, which shares the launcher's sandbox, is told which folders those are on its stdin.
// Strict snap (src/portal_folders.rs): the desktop's file chooser through the XDG Desktop Portal; the document portal gives the whole
// snap the access and keeps it across restarts; the sidecar is told the same way. Every other build reads with the user's own
// permissions: no Folders view (folders_available is false), and the sidecar still verifies every folder before it registers it.

/// Whether this build has a Folders view (and passes `--folder-grants-on-stdin`).
#[tauri::command]
fn folders_available() -> bool {
    #[cfg(feature = "mas")]
    {
        true
    }
    #[cfg(all(target_os = "linux", not(feature = "mas")))]
    {
        portal_folders::available()
    }
    #[cfg(not(any(feature = "mas", target_os = "linux")))]
    {
        false
    }
}

/// The sidecar's record of the chosen folders (an empty list in a build without a Folders view).
#[allow(unused_variables)]
fn folders_record(app: &tauri::AppHandle) -> String {
    #[cfg(feature = "mas")]
    {
        app.state::<folder_grants::Grants>().record()
    }
    #[cfg(all(target_os = "linux", not(feature = "mas")))]
    {
        app.state::<portal_folders::Grants>().record()
    }
    #[cfg(not(any(feature = "mas", target_os = "linux")))]
    {
        "{\"folder_grants\":[]}\n".to_string()
    }
}

/// Tell a running sidecar which folders are chosen now (after a change; at start, start_native does it).
fn notify_sidecar_of_folders(app: &tauri::AppHandle) {
    if !folders_available() {
        return;
    }
    let line = folders_record(app);
    if let Some(running) = app.state::<Server>().lock().as_mut() {
        let _ = running.child.send_line(&line);
    }
}

#[allow(unused_variables)]
#[tauri::command]
fn folders_list(app: tauri::AppHandle) -> String {
    #[cfg(feature = "mas")]
    {
        app.state::<folder_grants::Grants>().list_json()
    }
    #[cfg(all(target_os = "linux", not(feature = "mas")))]
    {
        app.state::<portal_folders::Grants>().list_json()
    }
    #[cfg(not(any(feature = "mas", target_os = "linux")))]
    {
        "[]".to_string()
    }
}

/// Show the folder chooser and keep what the person picks. Returns how many folders were added. Mac App Store flavour: the system's
/// folder panel (AppKit, main thread). Strict snap: the desktop's file chooser through the portal (a D-Bus call that waits for the person).
#[tauri::command]
async fn folders_choose(app: tauri::AppHandle) -> Result<usize, String> {
    #[cfg(feature = "mas")]
    let added = {
        let (tx, rx) = std::sync::mpsc::channel();
        let handle = app.clone();
        app.run_on_main_thread(move || {
            let r = match objc2::MainThreadMarker::new() {
                Some(mtm) => handle.state::<folder_grants::Grants>().choose(mtm),
                None => Err("The folder panel could not be shown.".to_string()),
            };
            let _ = tx.send(r);
        })
        .map_err(|e| format!("The folder panel could not be shown: {e}"))?;
        // The person may take as long as they like in the panel: wait off the async runtime.
        tauri::async_runtime::spawn_blocking(move || rx.recv())
            .await
            .map_err(|e| format!("The folder panel failed: {e}"))?
            .map_err(|_| "The folder panel closed unexpectedly.".to_string())??
    };
    #[cfg(all(target_os = "linux", not(feature = "mas")))]
    let added = {
        if !portal_folders::available() {
            return Err("This build reads folders with your own permissions: no folder needs to be chosen here.".to_string());
        }
        let handle = app.clone();
        tauri::async_runtime::spawn_blocking(move || handle.state::<portal_folders::Grants>().choose())
            .await
            .map_err(|e| format!("The file chooser failed: {e}"))??
    };
    #[cfg(not(any(feature = "mas", target_os = "linux")))]
    let added: usize = 0;
    if added > 0 {
        notify_sidecar_of_folders(&app);
    }
    Ok(added)
}

/// Remove a folder: the launcher stops using it first, then the sidecar is told (it ends what it registered from it).
#[tauri::command]
fn folders_remove(app: tauri::AppHandle, id: String) -> Result<(), String> {
    #[cfg(feature = "mas")]
    app.state::<folder_grants::Grants>().remove(&id)?;
    #[cfg(all(target_os = "linux", not(feature = "mas")))]
    app.state::<portal_folders::Grants>().remove(&id)?;
    #[cfg(not(any(feature = "mas", target_os = "linux")))]
    let _ = &id;
    notify_sidecar_of_folders(&app);
    Ok(())
}

/// The compiled Tauri context. A function (not inline in `main`) so the tests can inspect exactly
/// what the build embedded: the configuration and the injected global API script.
fn context() -> tauri::Context {
    tauri::generate_context!()
}

fn main() {
    // The credential store's master key is read from the OS store once per run, when it is first needed (every flavour).
    let builder = tauri::Builder::default()
        .manage(Server(Mutex::new(None)))
        .manage(credentials_key::Cache::default())
        .manage(KeylessStart::default())
        .manage(KeyMismatch::default());
    // Mac App Store flavour: the granted folders are resolved and accessed again before the window can start the sidecar.
    #[cfg(feature = "mas")]
    let builder = builder.manage(folder_grants::Grants::default()).setup(|app| {
        if let Some(window) = app.get_webview_window("main") {
            let _ = window.set_title(STORE_WINDOW_TITLE);
        }
        if let Ok(dir) = app.path().app_config_dir() {
            app.state::<folder_grants::Grants>().init(&dir);
        }
        Ok(())
    });
    // Strict snap: the folders chosen through the desktop's file chooser are loaded before the window can start the sidecar.
    #[cfg(all(target_os = "linux", not(feature = "mas")))]
    let builder = builder.manage(portal_folders::Grants::default()).setup(|app| {
        if let Ok(dir) = app.path().app_config_dir() {
            app.state::<portal_folders::Grants>().init(&dir);
        }
        Ok(())
    });
    let app = builder
        .plugin(guard::plugin())
        // One list for both flavours: an entry marked `#[cfg(not(feature = "mas"))]` exists in the default flavour only,
        // one marked `#[cfg(feature = "mas")]` in the Mac App Store flavour only (tests/test_launcher_tauri_config.py).
        .invoke_handler(tauri::generate_handler![
            start_native,
            stop_native,
            open_ui,
            signin_requests,
            signin_decide,
            legacy_service_warning,
            device_report,
            #[cfg(not(feature = "mas"))]
            docker_available,
            #[cfg(not(feature = "mas"))]
            advanced_docker_up,
            #[cfg(not(feature = "mas"))]
            advanced_docker_down,
            #[cfg(not(feature = "mas"))]
            advanced_docker_purge,
            #[cfg(not(feature = "mas"))]
            list_installable_apps,
            #[cfg(not(feature = "mas"))]
            apps_status,
            #[cfg(not(feature = "mas"))]
            apply_selected_apps,
            linked_urls_status,
            linked_url_open,
            folders_available,
            folders_list,
            folders_choose,
            folders_remove,
            #[cfg(feature = "mas")]
            store_identity,
            model_status,
            model_detect,
            model_list,
            model_use_local,
            model_set_remote,
            model_test,
            model_remove,
            config_action,
            agents_list,
            agents_connect,
            agents_disconnect,
            about::about_info,
            about::about_text,
            flavour
        ])
        .build(context())
        .expect("error while building the ReDevOps launcher");

    // One copy of the app per user: a second one (a double-click, autostart plus a manual start) ends here, before it can
    // start a second control plane over the same data or make a second credential key. It first asks the running copy to
    // show and focus its window, so a second double-click brings the app forward (review N7). A folder that cannot be
    // locked does not stop the app.
    if let Ok(dir) = app.path().app_data_dir() {
        match credentials_key::instance_lock(&dir) {
            credentials_key::Instance::Only(lock) => {
                app.manage(InstanceLock(lock));
                let _ = credentials_key::take_show_request(&dir); // one left from before this copy is not for it
                let handle = app.handle().clone();
                std::thread::spawn(move || loop {
                    std::thread::sleep(SHOW_REQUEST_POLL);
                    if credentials_key::take_show_request(&dir) {
                        if let Some(window) = handle.get_webview_window("main") {
                            let _ = window.unminimize();
                            let _ = window.show();
                            let _ = window.set_focus();
                        }
                    }
                });
            }
            credentials_key::Instance::Another => {
                let _ = credentials_key::request_show(&dir);
                std::process::exit(0)
            }
            credentials_key::Instance::Unknown => {}
        }
    }

    // SIGTERM / SIGINT / SIGHUP become a graceful `exit(0)` request so the Exit hook below runs (stops the control
    // plane, deletes the redirect pages). A second signal, or an exit that does not happen within 5 s, forces the
    // same cleanup and ends the process. SIGKILL cannot be handled (documented in signals.rs).
    #[cfg(unix)]
    {
        let handle = app.handle().clone();
        // If the handlers cannot be installed the OS default action stays (no output: this crate prints nothing).
        let _ = signals::start(move |sig, n| {
            let h = handle.clone();
            let force = move || {
                h.state::<Server>().stop();
                opener::cleanup_all();
                std::process::exit(signals::exit_code_for(sig));
            };
            if n > 1 {
                force();
            }
            handle.exit(0);
            std::thread::spawn(move || {
                std::thread::sleep(std::time::Duration::from_secs(5));
                force();
            });
        });
    }

    app.run(|app_handle, event| {
        // Mac App Store flavour: a folder handed to the app by LaunchServices ("Open With", a drop on the Dock icon,
        // `open -a`) comes with access for this process; keep it like a folder picked in the panel.
        #[cfg(feature = "mas")]
        if let tauri::RunEvent::Opened { urls } = &event {
            let paths: Vec<std::path::PathBuf> = urls.iter().filter_map(|u| u.to_file_path().ok()).collect();
            if app_handle.state::<folder_grants::Grants>().add_paths(&paths).0 > 0 {
                notify_sidecar_of_folders(app_handle);
            }
        }
        // Quit (Cmd+Q, last window closed, tray/menu quit): never leave the control plane behind.
        if let tauri::RunEvent::Exit = event {
            app_handle.state::<Server>().stop();
            opener::cleanup_all();
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;
    use sha2::{Digest, Sha256};

    /// B8-01 N-L5: the home learns from open_ui why the running service has no saved keys, and nothing when it has them.
    #[test]
    fn the_open_answer_carries_why_the_saved_keys_cannot_be_read() {
        let note = |problem, mismatch, saved| KeyNote { problem, mismatch, saved, unlock: true };
        let v: serde_json::Value = serde_json::from_str(&open_answer(&opener::Opened::Confirmed, "http://127.0.0.1:1/", false,
                                                                     &note("the prompt was cancelled", "", true))).unwrap();
        assert_eq!(v["opened"], "confirmed");
        assert_eq!(v["key_problem"], "the prompt was cancelled");
        assert_eq!(v["key_mismatch"], "");
        assert_eq!(v["key_saved"], true);
        assert_eq!(v["key_store"], credentials_key::STORE_NAME, "the home names this platform's store (B8-01 N-C2)");
        let v: serde_json::Value =
            serde_json::from_str(&open_answer(&opener::Opened::Started, "http://127.0.0.1:1/", false, &note("", "", true))).unwrap();
        assert_eq!(v["key_problem"], "");
        // B8-01 W-N2 / W-C7: a key that does not open the saved keys, and a folder that holds none, are said to the home
        let v: serde_json::Value =
            serde_json::from_str(&open_answer(&opener::Opened::Started, "http://127.0.0.1:1/", false, &note("", "other key", false))).unwrap();
        assert_eq!((v["key_problem"].as_str(), v["key_mismatch"].as_str(), v["key_saved"].as_bool()), (Some(""), Some("other key"), Some(false)));
        assert_eq!(v["key_unlock"], true);
        let v: serde_json::Value = serde_json::from_str(&open_answer(&opener::Opened::Started, "http://127.0.0.1:1/", false,
                                                                     &KeyNote { problem: "item gone", mismatch: "", saved: true, unlock: false })).unwrap();
        assert_eq!(v["key_unlock"], false, "a missing item: no unlock step (B8-01 N-D4)");
        let m = KeyMismatch::default();
        assert_eq!(m.get(), "");
        m.set("other key");
        assert_eq!(m.get(), "other key");
        let k = KeylessStart::default();
        k.set_why("locked");
        assert_eq!(k.why(), "", "a service that has its keys says nothing");
        k.0.store(true, std::sync::atomic::Ordering::SeqCst);
        assert_eq!(k.why(), "locked");
    }

    /// Linux audit M2 / B4-04: a packaged build (deb, AppImage, DMG, Windows: no developer override, no snap) never shows the
    /// developer message; it says in plain words what to do. The snap without its Docker permission says so too.
    #[cfg(not(feature = "mas"))]
    #[test]
    fn a_packaged_launcher_explains_the_apps_screen_in_plain_words_never_with_a_variable_name() {
        let never = |_: ()| -> bool { panic!("the docker interface is asked only inside the snap") };
        let packaged = apps_here_from(None, None, &|| never(()));
        assert_eq!(packaged, AppsHere::Unavailable(APPS_NOT_IN_THIS_BUILD));
        assert_eq!(apps_here_from(Some(String::new()), Some(String::new()), &|| never(())), packaged, "empty counts as unset");
        let snap_no_docker = apps_here_from(None, Some("/snap/railsapps/x1".into()), &|| false);
        assert_eq!(snap_no_docker, AppsHere::Unavailable(APPS_SNAP_WITHOUT_DOCKER));
        assert_eq!(
            apps_here_from(None, Some("/snap/railsapps/x1".into()), &|| true),
            AppsHere::Ready("/snap/railsapps/x1/apps/compose.yml".into())
        );
        assert_eq!(apps_here_from(Some("/dev/compose.yml".into()), None, &|| never(())), AppsHere::Ready("/dev/compose.yml".into()));
        for why in [APPS_NOT_IN_THIS_BUILD, APPS_SNAP_WITHOUT_DOCKER] {
            for dev_word in ["RDO_", "SNAP_", "SNAP (", "(dev)", "env", "set", "compose.yml", "$"] {
                assert!(!why.contains(dev_word), "{dev_word:?} in {why:?}");
            }
            assert!(why.contains("Suite services") && why.contains("terminal"), "it says what to do instead: {why}");
            assert!(!why.contains("  "), "the line continuations left no double space: {why}");
        }
        // the listing the page gets carries the reason, and the same words come back from status and Apply
        if std::env::var_os("RDO_APPS_COMPOSE").is_none() && std::env::var_os("SNAP").is_none() {
            let v: serde_json::Value = serde_json::from_str(&list_installable_apps().unwrap()).unwrap();
            assert_eq!(v["unavailable"], APPS_NOT_IN_THIS_BUILD);
            assert_eq!(v["apps"].as_array().unwrap().len(), INSTALLABLE_APPS.len());
            assert_eq!(apps_status().unwrap_err(), APPS_NOT_IN_THIS_BUILD);
            assert_eq!(apply_selected_apps(vec![]).unwrap_err(), APPS_NOT_IN_THIS_BUILD);
        }
    }

    /// The Store build's window title is its product name (the overlay's `productName`, the App Store record's name).
    #[cfg(feature = "mas")]
    #[test]
    fn the_store_window_title_is_the_store_product_name() {
        let overlay: serde_json::Value = serde_json::from_str(include_str!("../tauri.mas.conf.json")).unwrap();
        assert_eq!(overlay["productName"], STORE_WINDOW_TITLE);
    }

    /// Review N5: a Start holds the Server lock while it waits for the service; the running check of an action does not wait
    /// for it, and counts a held lock as running (the safe side for the keyless check).
    #[test]
    fn the_running_check_does_not_wait_for_a_start_in_progress() {
        let server = Server(Mutex::new(None));
        assert!(!server.running_now(), "nothing started");
        let held = server.lock();
        let t = std::time::Instant::now();
        assert!(server.running_now(), "a Start in progress counts as running");
        assert!(t.elapsed() < std::time::Duration::from_secs(1));
        drop(held);
        assert!(!server.running_now());
    }

    /// The Store identity keeps only values of the form Apple requires; anything else becomes "" (the page then leaves the row out).
    #[test]
    fn the_store_identity_keeps_only_well_formed_values() {
        let v = |b: Option<&str>, s: Option<&str>, n: Option<&str>| -> serde_json::Value {
            serde_json::from_str(&store_identity_json(b.map(str::to_string), s.map(str::to_string), n.map(str::to_string))).unwrap()
        };
        assert_eq!(
            v(Some("io.redevops.agentic-apps.r0prime.mas"), Some("1.0"), Some("3")),
            serde_json::json!({"bundle_identifier": "io.redevops.agentic-apps.r0prime.mas", "version": "1.0", "build": "3"})
        );
        assert_eq!(v(None, None, None), serde_json::json!({"bundle_identifier": "", "version": "", "build": ""}));
        for bad in ["noDots", "a..b", ".a.b", "a.b/c", "a.b c", "a.<b>", ""] {
            assert_eq!(v(Some(bad), Some("1.0"), Some("3"))["bundle_identifier"], "", "{bad}");
        }
        for bad in ["1.0-beta", "1.0.0.1", "v1", "1..0", "", "1.0 (3)", "1234567890"] {
            assert_eq!(v(Some("a.b"), Some(bad), Some(bad)), serde_json::json!({"bundle_identifier": "a.b", "version": "", "build": ""}), "{bad}");
        }
    }

    /// The Apps screen's `.env`: a new file (from .env.example's empty lines) gets every required key; an `.env` from
    /// an earlier launcher (two secrets, no profile, no database passwords) gets the missing ones appended once; a value
    /// already set, the user's or an earlier generated one, is never changed.
    #[cfg(not(feature = "mas"))]
    #[test]
    fn apps_env_gets_every_required_key_and_keeps_what_is_set() {
        let mut n = 0;
        let mut fake = || {
            n += 1;
            format!("gen{n}")
        };
        let example = "APPS_TAG=stable\nAGENTIC_OS_PROFILE=\nTWENTY_APP_SECRET=\nTWENTY_DB_PASSWORD=\nTENANT=x\n";
        let new = env_with_required(example, &mut fake).unwrap();
        let head: Vec<&str> = new.lines().take(5).collect();
        assert_eq!(head[..2], ["APPS_TAG=stable", "AGENTIC_OS_PROFILE=development"], "{new}");
        assert!(head[2].starts_with("TWENTY_APP_SECRET=gen") && head[3].starts_with("TWENTY_DB_PASSWORD=gen") && head[4] == "TENANT=x",
                "empty lines are filled in place: {new}");
        for (key, _) in APPS_REQUIRED_ENV {
            let vals: Vec<&str> = new.lines().filter_map(|l| env_value(l, key)).collect();
            assert_eq!(vals.len(), 1, "{key}: exactly one line");
            assert!(!vals[0].is_empty(), "{key}: filled");
        }
        assert!(new.lines().any(|l| l.starts_with("OUTREACH_BASIC_AUTH=operator:gen")), "{new}");
        assert_eq!(env_with_required(&new, &mut fake), None, "a second call must change nothing");

        let older = "TWENTY_APP_SECRET=keep1\nPOSTIZ_JWT_SECRET=keep2";
        let updated = env_with_required(older, &mut fake).unwrap();
        assert!(updated.starts_with("TWENTY_APP_SECRET=keep1\nPOSTIZ_JWT_SECRET=keep2\n"), "{updated}");
        assert_eq!(updated.lines().filter_map(|l| env_value(l, "AGENTIC_OS_PROFILE")).collect::<Vec<_>>(), vec!["development"]);

        let chosen = "AGENTIC_OS_PROFILE=\"production\" # mine\n";
        let kept = env_with_required(chosen, &mut fake).unwrap();
        assert!(kept.starts_with(chosen), "the chosen profile line stays as written: {kept}");
        assert_eq!(kept.lines().filter(|l| l.starts_with("AGENTIC_OS_PROFILE=")).count(), 1);
        assert_eq!(env_value("TWENTY_APP_SECRET_OLD=x", "TWENTY_APP_SECRET"), None, "a longer key is not the key");
    }

    #[cfg(not(feature = "mas"))]
    #[test]
    fn a_refused_pull_says_what_to_check_and_nothing_else_does() {
        for refused in [
            "exit 1\n\n suite-revenue Error Head \"https://ghcr.io/v2/redevops-io/rails-suite-revenue/manifests/0.8.6\": denied",
            "Error response from daemon: unauthorized",
            "unexpected status: 403 Forbidden",
            "pull access denied, repository does not exist or may require authorization: authorization failed: no basic auth credentials",
        ] {
            assert!(with_registry_hint(refused.to_string(), false).contains("`docker logout ghcr.io`"), "{refused}");
            assert!(with_registry_hint(refused.to_string(), true).contains("snap run --shell railsapps -c 'docker logout ghcr.io'"), "{refused}");
            assert!(with_registry_hint(refused.to_string(), true).contains("SUITE_VERSION"), "{refused}");
        }
        for other in [
            "permission denied while trying to connect to the Docker daemon socket at unix:///var/run/docker.sock",
            "required variable TWENTY_APP_SECRET is missing a value",
        ] {
            assert_eq!(with_registry_hint(other.to_string(), true), other);
        }
    }

    #[cfg(not(feature = "mas"))]
    #[test]
    fn a_docker_refusal_names_the_remedy_first_and_keeps_what_docker_said() {
        let cases = [
            ("exit 1\n\npermission denied while trying to connect to the Docker daemon socket at unix:///var/run/docker.sock: Get \"http://%2Fvar%2Frun%2Fdocker.sock/v1.51/containers/json\": dial unix /var/run/docker.sock: connect: permission denied", "docker group"),
            ("Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?", "Docker is not running"),
            // the wording of newer docker CLIs; the bundled compose 2.40.3 still printed the older text (the case above)
            ("failed to connect to the docker API at unix:///var/run/docker.sock; check if the path is correct and if the daemon is running: dial unix /var/run/docker.sock: connect: no such file or directory", "Docker is not running"),
            ("permission denied while trying to connect to the docker API at unix:///var/run/docker.sock", "docker group"),
            ("Error response from daemon: client version 1.43 is too old. Minimum supported API version is 1.44, please upgrade your client to a newer version", "newer than"),
            ("Error response from daemon: client version 1.52 is too new. Maximum supported API version is 1.41", "too old for this app"),
        ];
        for (said, remedy) in cases {
            for in_snap in [false, true] {
                let shown = with_docker_hint(said.to_string(), in_snap);
                let first = shown.split("\n\nWhat Docker said: ").next().unwrap();
                assert!(first.contains(remedy) && !first.contains(said), "the remedy comes first, on its own: {shown}");
                assert!(shown.ends_with(&format!("What Docker said: {said}")), "the raw error stays underneath: {shown}");
            }
        }
        let snap = with_docker_hint(cases[0].0.to_string(), true);
        assert!(snap.contains("sudo snap connect railsapps:docker") && snap.contains("sudo usermod -aG docker"), "{snap}");
        assert!(!with_docker_hint(cases[0].0.to_string(), false).contains("snap connect"));
        assert!(with_docker_hint(cases[4].0.to_string(), true).contains("snap refresh railsapps"));
        for other in ["required variable TWENTY_APP_SECRET is missing a value", "Error response from daemon: unauthorized"] {
            assert_eq!(with_docker_hint(other.to_string(), true), other);
        }
    }

    /// The agent commands, end to end, through a REAL sidecar (the source entry under a CPython, or the frozen binary in `RDO_SIDECAR`):
    /// connect makes a private token file whose value is never in what the launcher returns, list shows the agent, disconnect revokes it
    /// and removes the file, and an argument that could be read as an option never reaches the sidecar.
    /// `RDO_TEST_PYTHON=<python> cargo test agents_commands -- --ignored --test-threads=1` (or `RDO_SIDECAR=<frozen>`).
    #[test]
    #[ignore]
    fn agents_commands_connect_list_and_disconnect_through_the_real_sidecar() {
        let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../..").canonicalize().unwrap();
        let home = std::env::temp_dir().join(format!("rdo-agents-test-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&home);
        std::fs::create_dir_all(&home).unwrap();
        for k in ["HOME", "USERPROFILE"] {
            std::env::set_var(k, &home);
        }
        std::env::set_var("XDG_STATE_HOME", home.join("state"));
        std::env::set_var("LOCALAPPDATA", home.join("state"));
        std::env::set_var("PYTHONPATH", &root);
        if std::env::var("RDO_SIDECAR").is_err() {
            let py = std::env::var("RDO_TEST_PYTHON").expect("set RDO_SIDECAR or RDO_TEST_PYTHON");
            let entry = root.join("packaging").join("sidecar_main.py");
            let (wrapper, body) = if cfg!(windows) {
                // the sidecar's environment never carries PYTHONPATH (src/sidecar_env.rs): the source entry's wrapper sets it
                (home.join("sidecar.cmd"), format!("@echo off\r\nset \"PYTHONPATH={}\"\r\n\"{}\" \"{}\" %*\r\n", root.display(), py, entry.display()))
            } else {
                (home.join("sidecar.sh"), format!("#!/bin/sh\nPYTHONPATH=\"{}\" exec \"{}\" \"{}\" \"$@\"\n", root.display(), py, entry.display()))
            };
            std::fs::write(&wrapper, body).unwrap();
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                std::fs::set_permissions(&wrapper, std::fs::Permissions::from_mode(0o755)).unwrap();
            }
            std::env::set_var("RDO_SIDECAR", &wrapper);
        }

        let listed = |json: &str| -> Vec<serde_json::Value> { serde_json::from_str::<serde_json::Value>(json).unwrap()["agents"].as_array().unwrap().clone() };
        assert!(listed(&agents_list().expect("list")).is_empty(), "no agent exists until one is connected");

        // an option-looking name or id, an unknown client, never reach the sidecar
        assert!(agents_connect("--grants=everything".to_string(), "generic".to_string()).is_err());
        assert!(agents_connect("fine".to_string(), "not-a-client".to_string()).is_err());
        assert!(agents_disconnect("--all".to_string()).is_err());
        assert!(listed(&agents_list().unwrap()).is_empty());

        let out = agents_connect("Rust test agent".to_string(), "local-model".to_string()).expect("connect");
        let v: serde_json::Value = serde_json::from_str(&out).unwrap();
        let token_file = std::path::PathBuf::from(v["token_file"].as_str().unwrap());
        let token = std::fs::read_to_string(&token_file).unwrap().trim().to_string();
        assert!(token.starts_with("rla_") && !out.contains(&token), "the launcher returns the path of the token, never the token");
        assert_eq!(v["agent"]["grants"], serde_json::json!(["projects.read", "missions.read", "sources.read"]), "read-only by default; the launcher cannot widen it");
        assert_eq!(v["expires_in_days"].as_f64().unwrap(), 30.0);
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(std::fs::metadata(&token_file).unwrap().permissions().mode() & 0o777, 0o600);
        }
        // An installed build (a frozen sidecar with rails-mcp beside it, as every desktop build ships it) hands out the helper with the
        // token file, and the Node.js bridge only as the alternative; a source sidecar has no helper and hands out the bridge.
        // RDO_EXPECT_HELPER=1 (CI's installed-layout step) makes the helper hand-out required.
        let helper_name = if cfg!(windows) { "rails-mcp.exe" } else { "rails-mcp" };
        let bridge_entry = if v["mcp_server"]["command"].as_str().unwrap_or("") == "node" {
            assert!(std::env::var("RDO_EXPECT_HELPER").as_deref() != Ok("1"), "an installed layout must hand out the helper, not node: {out}");
            &v["mcp_server"]
        } else {
            let helper = std::path::PathBuf::from(v["mcp_server"]["command"].as_str().unwrap());
            assert_eq!(helper.file_name().and_then(|n| n.to_str()), Some(helper_name), "the helper is handed out: {out}");
            assert!(helper.is_file(), "the helper path handed to a client exists: {helper:?}");
            assert_eq!(v["mcp_server"]["args"], serde_json::json!([]));
            assert_eq!(v["mcp_server"]["env"], serde_json::json!({"RAILS_TOKEN_FILE": v["token_file"]}), "the helper reads the token file, never the token");
            assert_eq!(v["setup"].as_array().and_then(|a| a.last()).map(|e| e["client"].clone()), Some(serde_json::json!("node")), "Node.js only as the last alternative");
            &v["mcp_server_node"]
        };
        let bridge = std::path::PathBuf::from(bridge_entry["args"][0].as_str().unwrap());
        assert!(bridge.is_file(), "the bridge path handed to an MCP client must still exist after the sidecar that printed it has exited: {bridge:?}");
        assert!(!bridge.to_string_lossy().contains("_MEI"), "it must not point into the sidecar's temporary extraction directory");
        let agents = listed(&agents_list().unwrap());
        assert_eq!(agents.len(), 1);
        assert!(agents[0]["active"].as_bool().unwrap() && !agents_list().unwrap().contains(&token));
        let id = agents[0]["id"].as_str().unwrap().to_string();

        let gone = agents_disconnect(id.clone()).expect("disconnect");
        assert_eq!(serde_json::from_str::<serde_json::Value>(&gone).unwrap()["disconnected"], serde_json::json!(true));
        assert!(!token_file.exists(), "disconnecting removes the credential file");
        assert!(!listed(&agents_list().unwrap())[0]["active"].as_bool().unwrap());
        let _ = std::fs::remove_dir_all(&home);
    }

    #[test]
    fn agent_arguments_are_checked_before_they_reach_the_sidecar() {
        assert!(agent_name_ok("Gemini CLI"));
        assert!(!agent_name_ok("  "));
        assert!(!agent_name_ok("--grants=everything"));
        assert!(!agent_name_ok("line\nbreak"));
        assert!(!agent_name_ok(&"x".repeat(65)));
        assert!(agent_id_ok("agent_1a2b-3c"));
        assert!(!agent_id_ok("--all"));
        assert!(!agent_id_ok("a b"));
        assert!(!agent_id_ok(""));
    }

    /// The capability tauri-build resolved for THIS build (the copy it leaves in OUT_DIR for `generate_context!`): the
    /// default flavour compiles capabilities/default.json, the mas flavour capabilities-mas/mas.json, and nothing else.
    fn compiled_capabilities() -> serde_json::Value {
        serde_json::from_str(include_str!(concat!(env!("OUT_DIR"), "/capabilities.json"))).unwrap()
    }

    /// Every permission tauri-build defined for this build (the app's own and the core's), as compiled.
    const ACL_MANIFESTS: &str = include_str!(concat!(env!("OUT_DIR"), "/acl-manifests.json"));

    const DOCKER_COMMANDS: &[&str] =
        &["docker_available", "advanced_docker_up", "advanced_docker_down", "advanced_docker_purge", "list_installable_apps", "apps_status", "apply_selected_apps"];
    /// The Apps view's connected-client part, the Model view and the connections: the same in both flavours.
    const SHARED_VIEW_COMMANDS: &[&str] = &[
        "linked_urls_status",
        "linked_url_open",
        "model_status",
        "model_detect",
        "model_list",
        "model_use_local",
        "model_set_remote",
        "model_test",
        "model_remove",
        "config_action",
    ];

    fn permission(command: &str) -> String {
        format!("allow-{}", command.replace('_', "-"))
    }

    #[test]
    fn the_flavour_and_its_compiled_capability_agree() {
        let caps = compiled_capabilities();
        let map = caps.as_object().expect("identifier -> capability");
        let ids: Vec<&String> = map.keys().collect();
        let perms: Vec<String> = map.values().flat_map(|c| c["permissions"].as_array().unwrap().iter().map(|p| p.as_str().unwrap().to_string())).collect();
        assert!(perms.contains(&permission("flavour")));
        if cfg!(feature = "mas") {
            assert_eq!(flavour(), "mas");
            assert_eq!(ids, ["mas"], "the mas flavour compiles only its own capability");
            for c in DOCKER_COMMANDS {
                assert!(!perms.contains(&permission(c)), "{c} must not be granted in the mas flavour");
            }
            for c in SHARED_VIEW_COMMANDS {
                assert!(perms.contains(&permission(c)), "{c}");
            }
            assert!(!perms.iter().any(|p| p.contains("docker") || p.contains("compose") || p.contains("install")), "{perms:?}");
            // not even defined: build.rs removes the other flavour's autogenerated permission files before tauri-build runs
            for c in DOCKER_COMMANDS {
                assert!(!ACL_MANIFESTS.contains(&format!("\"{c}\"")), "{c} is defined in the mas ACL");
            }
        } else {
            assert_eq!(flavour(), "default");
            assert_eq!(ids, ["default"]);
            for c in DOCKER_COMMANDS {
                assert!(perms.contains(&permission(c)), "{c}");
            }
            for c in SHARED_VIEW_COMMANDS {
                assert!(perms.contains(&permission(c)), "{c} is in both flavours");
            }
            // the Folders view is in both flavours since release finding SNAP-B2 (the strict snap's portal folders)
            for c in ["folders_available", "folders_list", "folders_choose", "folders_remove"] {
                assert!(perms.contains(&permission(c)), "{c} is in both flavours");
            }
            for c in ["store_identity"] {
                assert!(!perms.contains(&permission(c)), "{c} belongs to the mas flavour only");
                assert!(!ACL_MANIFESTS.contains(&format!("\"{c}\"")), "{c} is defined in the default ACL");
            }
        }
    }

    /// R0-prime defect c: the UI calls `window.__TAURI__.core.invoke`, which only exists when the
    /// global API script is compiled in (`app.withGlobalTauri`). v0.3.2 shipped without it (0
    /// `__TAURI_IIFE__` markers in the binary), so every button was dead.
    #[test]
    fn the_global_tauri_api_is_compiled_in() {
        let ctx = context();
        assert!(ctx.config().app.with_global_tauri, "app.withGlobalTauri must be true");
        let dump = format!("{ctx:?}");
        assert!(
            dump.contains("plugin_global_api_scripts: Some("),
            "no global API script embedded in the context"
        );
        assert!(dump.contains("__TAURI_IIFE__"), "the embedded script is not the global API bundle");
    }

    /// The launcher webview CSP (RC3). The exact string is pinned here, in tauri.conf.json (compared by
    /// tests/test_launcher_tauri_config.py) and in the headless-browser test, which serves the page with it.
    const EXPECTED_CSP: &str = "default-src 'none'; script-src 'self'; style-src 'self'; img-src data:; connect-src ipc: http://ipc.localhost; base-uri 'none'; form-action 'none'; frame-ancestors 'none'; object-src 'none'";

    fn text_of(assets: &dyn tauri::Assets<tauri::Wry>, name: &str) -> String {
        let key: tauri::utils::assets::AssetKey = name.into();
        String::from_utf8(assets.get(&key).unwrap_or_else(|| panic!("{name} is not embedded")).into_owned()).unwrap()
    }

    #[test]
    fn the_launcher_csp_is_compiled_in_exactly_as_configured() {
        let ctx = context();
        match &ctx.config().app.security.csp {
            Some(tauri::utils::config::Csp::Policy(p)) => assert_eq!(p, EXPECTED_CSP),
            other => panic!("app.security.csp must be the policy string, got {other:?}"),
        }
        // dev builds must not run under a different (looser) policy
        assert!(ctx.config().app.security.dev_csp.is_none(), "no separate devCsp");
        for forbidden in ["'unsafe-inline'", "'unsafe-eval'", "'wasm-unsafe-eval'", "*", "blob:", "filesystem:", "http:", "https:", "ws:", "wss:", "'strict-dynamic'"] {
            assert!(!EXPECTED_CSP.split_whitespace().any(|t| t.trim_end_matches(';') == forbidden), "{forbidden}");
        }
        for must in ["default-src 'none'", "script-src 'self'", "style-src 'self'", "base-uri 'none'", "form-action 'none'", "frame-ancestors 'none'"] {
            assert!(EXPECTED_CSP.contains(must), "{must}");
        }
    }

    #[test]
    fn the_other_security_options_are_left_at_their_strict_defaults() {
        let ctx = context();
        let sec = &ctx.config().app.security;
        assert!(matches!(sec.dangerous_disable_asset_csp_modification, tauri::utils::config::DisabledCspModificationKind::Flag(false)));
        assert!(!sec.asset_protocol.enable, "the asset protocol (file access from the page) stays off");
        assert!(matches!(sec.pattern, tauri::utils::config::PatternKind::Brownfield));
        assert!(sec.headers.as_ref().is_some_and(|h| h.x_content_type_options.is_some()));
    }

    /// The page's scripts are external files served from the app origin (script-src 'self'); there is no
    /// inline script, inline style, inline handler or script URL for Tauri to hash or for a CSP to need.
    #[test]
    fn the_embedded_page_has_only_external_scripts_and_styles_and_nothing_else_ships() {
        let ctx = context();
        let mut names: Vec<String> = ctx.assets.iter().map(|(k, _)| k.to_string()).collect();
        names.sort();
        assert_eq!(names, ["/app.css", "/app.js", "/index.html"], "the webview may only be able to load these files");

        let html = text_of(&*ctx.assets, "/index.html");
        assert!(html.contains("<script src=\"app.js\" defer=\"\"></script>"), "{html}");
        assert!(html.contains("<link rel=\"stylesheet\" href=\"app.css\">"), "{html}");
        assert_eq!(html.matches("<script").count(), 1, "exactly one script element");
        assert!(!html.contains("<style"), "no inline <style>");
        assert!(!html.contains(" style="), "no style attributes");
        assert!(!html.contains("javascript:") && !html.contains("<iframe") && !html.contains("<form") && !html.contains("<object") && !html.contains("<embed"));
        assert!(!html.contains("<a "), "the page has no links: nothing that could navigate the webview");
        let handlers = regex_free_on_attributes(&html);
        assert!(handlers.is_empty(), "inline event handlers: {handlers:?}");
        // Tauri adds a 'sha256-...' source to script-src for every .js file it embeds (the only hash source it
        // can add here, since there is no inline script body); it must be exactly the hash of app.js.
        let hashes: Vec<String> = ctx.assets.csp_hashes(&"/index.html".into()).map(|h| format!("{h:?}")).collect();
        let source = format!("'sha256-{}'", b64(&Sha256::digest(text_of(&*ctx.assets, "/app.js").as_bytes())));
        let want = format!("{:?}", tauri::utils::assets::CspHash::Script(&source));
        assert_eq!(hashes, [want], "only the hash of app.js is expected on the document");

        let js = text_of(&*ctx.assets, "/app.js");
        for banned in ["eval(", "new Function", "innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "javascript:", "setTimeout(\"", "setInterval(\"", "http://", "https://", "fetch(", "XMLHttpRequest", "WebSocket", "window.open", "confirm(", "alert(", "prompt(", "location.", "localStorage", "sessionStorage", "import("] {
            assert!(!js.contains(banned), "app.js must not contain {banned}");
        }
        let css = text_of(&*ctx.assets, "/app.css");
        assert!(!css.contains("@import") && !css.contains("url("), "app.css must not load anything");
    }

    fn b64(bytes: &[u8]) -> String {
        const A: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
        let mut s = String::new();
        for c in bytes.chunks(3) {
            let n = (u32::from(c[0]) << 16) | (u32::from(*c.get(1).unwrap_or(&0)) << 8) | u32::from(*c.get(2).unwrap_or(&0));
            for i in 0..4 {
                if i <= c.len() { s.push(A[((n >> (18 - 6 * i)) & 63) as usize] as char) } else { s.push('=') }
            }
        }
        s
    }

    /// `on<event>=` attributes in tag text (a CSP would block them; the page must not rely on any).
    fn regex_free_on_attributes(html: &str) -> Vec<String> {
        html.split(|c: char| c.is_whitespace() || c == '<')
            .filter(|w| w.len() > 3 && w.starts_with("on") && w.contains('=') && w[2..].chars().take_while(|c| *c != '=').all(|c| c.is_ascii_lowercase()))
            .map(str::to_string)
            .collect()
    }

    // ---- the compiled default window icon (the rAIls mark; D-LIC-11 history: the "Re" artwork must not return) -------

    /// Minimal zlib/DEFLATE decoder (stored, fixed and dynamic blocks; after RFC 1951 / zlib's puff.c), so the
    /// test can decode `icons/32x32.png` without adding a dependency to the launcher.
    fn inflate(zlib: &[u8]) -> Vec<u8> {
        struct Bits<'a> { d: &'a [u8], pos: usize, bit: u32, cnt: u32 }
        impl Bits<'_> {
            fn need(&mut self, n: u32) -> u32 {
                while self.cnt < n {
                    self.bit |= (self.d[self.pos] as u32) << self.cnt;
                    self.pos += 1;
                    self.cnt += 8;
                }
                let v = self.bit & ((1u32 << n) - 1);
                self.bit >>= n;
                self.cnt -= n;
                v
            }
        }
        // canonical Huffman table: (count per length, symbols ordered by code)
        fn build(lengths: &[u8]) -> ([u16; 16], Vec<u16>) {
            let mut count = [0u16; 16];
            for &l in lengths { count[l as usize] += 1; }
            let mut offs = [0u16; 16];
            for i in 1..15 { offs[i + 1] = offs[i] + count[i]; }
            let mut syms = vec![0u16; lengths.len()];
            for (sym, &l) in lengths.iter().enumerate() {
                if l != 0 { syms[offs[l as usize] as usize] = sym as u16; offs[l as usize] += 1; }
            }
            (count, syms)
        }
        fn decode(b: &mut Bits, t: &([u16; 16], Vec<u16>)) -> usize {
            let (mut code, mut first, mut index) = (0i32, 0i32, 0i32);
            for len in 1..16 {
                code |= b.need(1) as i32;
                let c = t.0[len] as i32;
                if code - c < first { return t.1[(index + (code - first)) as usize] as usize; }
                index += c;
                first += c;
                first <<= 1;
                code <<= 1;
            }
            panic!("bad huffman code");
        }
        const LBASE: [u16; 29] = [3,4,5,6,7,8,9,10,11,13,15,17,19,23,27,31,35,43,51,59,67,83,99,115,131,163,195,227,258];
        const LEXT: [u8; 29] = [0,0,0,0,0,0,0,0,1,1,1,1,2,2,2,2,3,3,3,3,4,4,4,4,5,5,5,5,0];
        const DBASE: [u16; 30] = [1,2,3,4,5,7,9,13,17,25,33,49,65,97,129,193,257,385,513,769,1025,1537,2049,3073,4097,6145,8193,12289,16385,24577];
        const DEXT: [u8; 30] = [0,0,0,0,1,1,2,2,3,3,4,4,5,5,6,6,7,7,8,8,9,9,10,10,11,11,12,12,13,13];
        assert_eq!(zlib[0] & 0x0f, 8, "zlib header: deflate");
        let mut b = Bits { d: zlib, pos: 2, bit: 0, cnt: 0 };
        let mut out: Vec<u8> = Vec::new();
        loop {
            let last = b.need(1);
            match b.need(2) {
                0 => {
                    b.bit = 0;
                    b.cnt = 0;
                    let len = u16::from_le_bytes([zlib[b.pos], zlib[b.pos + 1]]) as usize;
                    out.extend_from_slice(&zlib[b.pos + 4..b.pos + 4 + len]);
                    b.pos += 4 + len;
                }
                kind @ (1 | 2) => {
                    let (lt, dt) = if kind == 1 {
                        let mut l = [8u8; 288];
                        for x in l.iter_mut().take(256).skip(144) { *x = 9; }
                        for x in l.iter_mut().take(280).skip(256) { *x = 7; }
                        (build(&l), build(&[5u8; 30]))
                    } else {
                        let (nlen, ndist, ncode) = (b.need(5) as usize + 257, b.need(5) as usize + 1, b.need(4) as usize + 4);
                        const ORDER: [usize; 19] = [16,17,18,0,8,7,9,6,10,5,11,4,12,3,13,2,14,1,15];
                        let mut cl = [0u8; 19];
                        for &o in ORDER.iter().take(ncode) { cl[o] = b.need(3) as u8; }
                        let ct = build(&cl);
                        let mut lens = vec![0u8; nlen + ndist];
                        let mut i = 0;
                        while i < nlen + ndist {
                            let sym = decode(&mut b, &ct);
                            if sym < 16 { lens[i] = sym as u8; i += 1; continue; }
                            let (prev, rep) = match sym {
                                16 => (lens[i - 1], 3 + b.need(2)),
                                17 => (0, 3 + b.need(3)),
                                _ => (0, 11 + b.need(7)),
                            };
                            for _ in 0..rep { lens[i] = prev; i += 1; }
                        }
                        (build(&lens[..nlen]), build(&lens[nlen..]))
                    };
                    loop {
                        let sym = decode(&mut b, &lt);
                        if sym < 256 { out.push(sym as u8); continue; }
                        if sym == 256 { break; }
                        let sym = sym - 257;
                        let len = LBASE[sym] as usize + b.need(LEXT[sym] as u32) as usize;
                        let ds = decode(&mut b, &dt);
                        let dist = DBASE[ds] as usize + b.need(DEXT[ds] as u32) as usize;
                        for _ in 0..len { out.push(out[out.len() - dist]); }
                    }
                }
                _ => panic!("bad deflate block type"),
            }
            if last == 1 { break; }
        }
        out
    }

    /// Decode an 8-bit RGBA, non-interlaced PNG into (width, height, rgba) (all five filter types).
    fn decode_rgba_png(png: &[u8]) -> (u32, u32, Vec<u8>) {
        assert_eq!(&png[..8], b"\x89PNG\r\n\x1a\n");
        let (mut pos, mut idat, mut hdr) = (8usize, Vec::new(), None);
        while pos < png.len() {
            let len = u32::from_be_bytes(png[pos..pos + 4].try_into().unwrap()) as usize;
            let tag = &png[pos + 4..pos + 8];
            let data = &png[pos + 8..pos + 8 + len];
            match tag {
                b"IHDR" => hdr = Some((u32::from_be_bytes(data[0..4].try_into().unwrap()), u32::from_be_bytes(data[4..8].try_into().unwrap()), data[8], data[9], data[12])),
                b"IDAT" => idat.extend_from_slice(data),
                _ => {}
            }
            pos += 12 + len;
        }
        let (w, h, depth, colour, interlace) = hdr.expect("IHDR");
        assert_eq!((depth, colour, interlace), (8, 6, 0), "the icon must be 8-bit RGBA, not interlaced");
        let raw = inflate(&idat);
        let stride = w as usize * 4;
        assert_eq!(raw.len(), (stride + 1) * h as usize);
        let mut px = vec![0u8; stride * h as usize];
        for y in 0..h as usize {
            let f = raw[y * (stride + 1)];
            for x in 0..stride {
                let cur = raw[y * (stride + 1) + 1 + x];
                let a = if x >= 4 { px[y * stride + x - 4] } else { 0 };
                let up = if y > 0 { px[(y - 1) * stride + x] } else { 0 };
                let c = if x >= 4 && y > 0 { px[(y - 1) * stride + x - 4] } else { 0 };
                px[y * stride + x] = cur.wrapping_add(match f {
                    0 => 0,
                    1 => a,
                    2 => up,
                    3 => ((a as u16 + up as u16) / 2) as u8,
                    4 => {
                        let p = a as i32 + up as i32 - c as i32;
                        let (pa, pb, pc) = ((p - a as i32).abs(), (p - up as i32).abs(), (p - c as i32).abs());
                        if pa <= pb && pa <= pc { a } else if pb <= pc { up } else { c }
                    }
                    _ => panic!("bad PNG filter"),
                });
            }
        }
        (w, h, px)
    }

    /// The window icon compiled into the binary (tauri-codegen embeds `bundle.icon`'s first
    /// `.png` as the default window icon on macOS and Linux) is the rAIls mark's 32x32 icon, decoded
    /// RGBA for RGBA. A fingerprint of the previous artwork's pixels (taken from its decoded 32x32 RGBA, kept
    /// as a hash only) must not match.
    #[test]
    fn the_compiled_default_window_icon_is_the_rails_mark_32x32() {
        const OLD_RGBA_SHA256: &str = "c5070069b55e5bf69732713095d04e0f9e8079f13d0ffeec3f4d43acccd8b82c";
        let ctx = context();
        let icon = ctx.default_window_icon().expect("a default window icon is compiled in");
        let file = std::fs::read(concat!(env!("CARGO_MANIFEST_DIR"), "/icons/32x32.png")).unwrap();
        let (w, h, rgba) = decode_rgba_png(&file);
        assert_eq!((w, h), (32, 32));
        assert_eq!((icon.width(), icon.height()), (32, 32), "the compiled icon is the 32x32 asset");
        assert_eq!(icon.rgba(), &rgba[..], "compiled RGBA differs from icons/32x32.png");
        let digest: String = Sha256::digest(icon.rgba()).iter().map(|b| format!("{b:02x}")).collect();
        assert_ne!(digest, OLD_RGBA_SHA256, "the compiled icon is still the previous artwork");
        // plain geometry: the corners are transparent, the centre is opaque
        assert_eq!(icon.rgba()[3], 0, "top-left pixel is transparent (rounded corner)");
        let centre = (16 * 32 + 16) * 4;
        assert_eq!(icon.rgba()[centre + 3], 255);
        // development builds on macOS also embed the first `.icns` (the Dock icon of an unbundled run): its size is the new file's
        let icns_len = std::fs::metadata(concat!(env!("CARGO_MANIFEST_DIR"), "/icons/icon.icns")).unwrap().len();
        let dump = format!("{ctx:?}");
        if cfg!(target_os = "macos") && dump.contains("app_icon: Some(") {
            assert!(dump.contains(&format!("app_icon: Some([u8; {icns_len}])")), "the embedded .icns is not icons/icon.icns");
        }
    }

    /// Windows title and page title carry the product name of R0-prime (packaging/identity.json); the old
    /// "ReDevOps" heading is gone and the page shows no logo.
    #[test]
    fn the_window_and_the_page_are_named_agentic_apps_r0_prime_and_carry_no_logo() {
        let ctx = context();
        let w = &ctx.config().app.windows[0];
        assert_eq!(w.title, "Agentic Apps R0-prime");
        assert_eq!(w.label, "main");
        let html = text_of(&*ctx.assets, "/index.html");
        assert!(html.contains("<title>Agentic Apps R0-prime</title>"));
        assert!(html.contains("<h1>Agentic Apps R0-prime</h1>"));
        assert!(!html.contains("ReDevOps"), "the old heading must be gone");
        // The release line says the build's release state, from its About record (build.release_state, packaging/release_state.py):
        // the page's own words are only the fallback for a record that cannot be read, and they are the least a build can claim.
        assert!(html.contains("<p class=\"sub\" id=\"release-line\">Private candidate, release line r0-prime.</p>"));
        let js = text_of(&*ctx.assets, "/app.js");
        assert!(js.contains("line.textContent = label + \", release line \""), "the line is set from the record's release state");
        assert!(js.contains("st !== \"private-candidate\" && b.mode !== \"distribution\""), "a public state only from a distribution record");
        assert!(!html.contains("<img") && !html.contains("<svg") && !html.contains("icon.") && !html.contains(".png") && !html.contains(".icns"));
        assert!(html.contains("<link rel=\"icon\" href=\"data:,\">"), "an empty data: favicon so no icon request is made");
    }
}

#[cfg(all(test, not(feature = "mas")))]
mod own_snap_tests {
    use super::own_snap_from;

    #[test]
    fn another_snaps_environment_is_not_taken_for_this_snap() {
        let s = |v: &str| Some(v.to_string());
        assert_eq!(own_snap_from(s("/snap/railsapps/12"), s("railsapps")), s("/snap/railsapps/12"));
        assert_eq!(own_snap_from(s("/snap/code/180"), s("code")), None, "a deb started from the VS Code snap's terminal");
        assert_eq!(own_snap_from(s("/snap/code/180"), None), None);
        assert_eq!(own_snap_from(None, s("railsapps")), None);
    }
}
