// Opening the UI in the user's browser.
//
// What the browser is given carries no credential (docs/LOCAL_API_SECURITY.md 4.3): the URL holds only a sign-in
// transaction id (`#tx=`), which is not a secret. It may be seen in an opener's argument list, in a system log (snapd and
// dbus record the command lines of what they start; journald records Firefox's) and in the browser's history; with it alone
// nobody is signed in. The page commits to a verifier it keeps in memory, and its request is approved only when its
// connection belongs to this OS account or the person approves it in the app window.
//
// Linux (deb, AppImage, snap): the browser is given the loopback URL itself (`url_opener_command`; SNAP-B1). A local
// redirect FILE cannot work there: Ubuntu's default browser is the Firefox snap, whose confinement does not let it read a
// file under another snap's directory or a hidden folder of the home directory, so it showed "Access to the file was denied".
//
// macOS (Developer ID) and Windows keep the private redirect file below (written 0600 in a 0700 per-user directory, deleted
// after 60 s and on exit): their browsers read it, and the opener's argument list holds only its path.
//
// Every platform reports what the opener said (`wait_opener`): the window says "opened in your browser" only when the OS
// opener reported success; otherwise it shows the page's plain address, where a browser can ask to be signed in.
//
// Redirect semantics: `location.replace("http://127.0.0.1:<port>/#tx=<id>")` from a file: page is a top-level navigation from
// file: to http:, which Chromium, WebKit and Gecko allow; the fragment is part of the target URL and survives.

// The mas flavour opens through LaunchServices (launch_services below); the file-redirect opener is not used there.
#![cfg_attr(feature = "mas", allow(dead_code))]

use std::ffi::OsString;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::{Duration, SystemTime};

/// A redirect file is useless after the transaction expires (60 s); keep it that long and no longer.
pub const FILE_LIFETIME: Duration = Duration::from_secs(60);
/// Files older than this are removed whenever a new one is written (crash leftovers).
const STALE_AFTER: Duration = Duration::from_secs(120);
const PREFIX: &str = "open-";
const SUFFIX: &str = ".html";

/// Files this process wrote and has not removed yet (removed by the timers and on exit).
static PENDING: Mutex<Vec<PathBuf>> = Mutex::new(Vec::new());

fn pending() -> std::sync::MutexGuard<'static, Vec<PathBuf>> {
    PENDING.lock().unwrap_or_else(|e| e.into_inner())
}

/// The launch URL is built by this program (`capability::launch_url`) from a port, a validated base path and a
/// base64url transaction id. It is still refused unless it is exactly the URL those parts give: it is split into a port, a
/// base path and an id, each part is checked (port 1-65535 written without a leading zero, a base path by the rules of
/// `capability::valid_base_path`, a 16-64 character base64url id after `#tx=`), and the URL rebuilt from the parts
/// must equal the input. So the host is 127.0.0.1, there is one `#` and it starts `tx=`, and every character is inert
/// in an HTML attribute, a JavaScript string literal and a URL (no `%`, `?`, `&`, `@`, `\`, quote, space or angle
/// bracket).
pub fn launch_url_ok(url: &str) -> bool {
    launch_url_parts(url).is_some_and(|(port, base, code)| format!("http://127.0.0.1:{port}{base}/#tx={code}") == url)
}

/// `(port, base path, transaction id)` of a launch-shaped URL, each part valid on its own (see `launch_url_ok`).
fn launch_url_parts(url: &str) -> Option<(u16, &str, &str)> {
    let rest = url.strip_prefix("http://127.0.0.1:")?;
    let (head, code) = rest.split_once("/#tx=")?;
    let digits = head.bytes().take_while(u8::is_ascii_digit).count();
    let (port, base) = head.split_at(digits);
    let port = port.parse::<u16>().ok().filter(|p| *p != 0)?;
    let base_ok = base.is_empty()
        || (base.starts_with('/')
            && !base.ends_with('/')
            && !base.contains("//")
            && base.len() <= 128
            && base.bytes().all(|c| c.is_ascii_alphanumeric() || b"/-._~".contains(&c)));
    let code_ok = (16..=64).contains(&code.len()) && code.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'_');
    (base_ok && code_ok).then_some((port, base, code))
}

/// The redirect page for `url` (see `launch_url_ok`).
pub fn redirect_html(url: &str) -> Result<String, &'static str> {
    if !launch_url_ok(url) {
        return Err("refusing to write a redirect page for an unexpected URL");
    }
    Ok(format!(
        "<!doctype html>\n<html><head><meta charset=\"utf-8\">\n\
         <meta name=\"referrer\" content=\"no-referrer\">\n\
         <meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; script-src 'unsafe-inline'\">\n\
         <title>Opening Agentic Apps</title>\n\
         <noscript><meta http-equiv=\"refresh\" content=\"0;url={url}\"></noscript>\n\
         </head><body><p>Opening Agentic Apps&hellip;</p>\n\
         <script>location.replace(\"{url}\");</script>\n\
         </body></html>\n"
    ))
}

/// macOS and Windows: the program and arguments handed to the OS: only the FILE PATH, never the URL.
pub fn opener_command(path: &Path) -> (&'static str, Vec<OsString>) {
    let p: OsString = path.as_os_str().to_owned();
    if cfg!(target_os = "windows") {
        ("cmd", vec!["/C".into(), "start".into(), "".into(), p])
    } else if cfg!(target_os = "macos") {
        ("open", vec![p])
    } else {
        ("xdg-open", vec![p])
    }
}

/// Whether this platform hands the browser the URL itself (Linux) instead of a redirect file (macOS, Windows).
pub const OPENS_URL_DIRECTLY: bool = cfg!(target_os = "linux");

/// Inside a snap: snapd's own opener, by absolute path (a PATH lookup would find whatever the snap stages first, as the staged
/// xdg-utils did). `snapctl user-open <url>` asks snapd's user session agent to open the address with the host's default
/// browser; it needs no desktop portal and no file access by the browser, and it reports a failure in its exit status.
pub const SNAP_OPENER: &str = "/usr/bin/snapctl";

/// This app's snap name (snap/snapcraft.yaml `name:`).
pub const SNAP_NAME: &str = "railsapps";

/// Whether the launcher runs inside ITS OWN snap. `$SNAP` alone is not enough: a program started from another snap's
/// terminal (the VS Code snap, for one) inherits that snap's `$SNAP`, and a deb or AppImage launcher started there would then
/// ask `snapctl`, which refuses outside a snap. So: `$SNAP_NAME` is this snap's name, or this executable lives under `$SNAP`.
pub fn in_snap() -> bool {
    let snap = std::env::var_os("SNAP");
    let name = std::env::var_os("SNAP_NAME");
    let exe = std::env::current_exe().ok();
    in_own_snap(snap.as_deref(), name.as_deref(), exe.as_deref())
}

/// `in_snap` on given values (tests).
pub fn in_own_snap(snap: Option<&std::ffi::OsStr>, snap_name: Option<&std::ffi::OsStr>, exe: Option<&Path>) -> bool {
    let Some(snap) = snap.filter(|s| !s.is_empty()) else { return false };
    snap_name.is_some_and(|n| n == SNAP_NAME) || exe.is_some_and(|e| e.starts_with(Path::new(snap)))
}

/// Linux: the program and arguments that hand `url` to the desktop. With `launch`, only a launch URL (`launch_url_ok`);
/// otherwise only a linked app's canonical address (`link_url_ok`). Either way the argument is one inert word that no opener
/// can take for an option (it starts `http`). Inside a snap the address goes to snapd (`snapctl user-open`), which hands it to
/// the host's default browser; elsewhere `xdg-open`.
pub fn url_opener_command(url: &str, launch: bool, in_snap: bool) -> Result<(&'static str, Vec<OsString>), &'static str> {
    let ok = if launch { launch_url_ok(url) } else { link_url_ok(url) };
    if !ok {
        return Err("refusing to open an unexpected address");
    }
    Ok(if in_snap {
        (SNAP_OPENER, vec!["user-open".into(), url.into()])
    } else {
        ("xdg-open", vec![url.into()])
    })
}

/// How long to wait for the opener's answer. `xdg-open`, `gio`, `snapctl user-open`, `open` and `cmd /C start` hand the address
/// over and exit at once; an opener still running after this is running the browser itself (see `Opened::Started`).
pub const OPENER_WAIT: Duration = Duration::from_secs(5);

/// What the OS opener reported.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Opened {
    /// It exited with success: the desktop accepted the address and handed it to the browser.
    Confirmed,
    /// It still ran after the wait, so it gave no answer. On a desktop that `xdg-open` does not recognise it runs the browser
    /// itself and returns only when the browser closes; on Windows the launcher may start a Chromium browser directly. The
    /// address was handed over, but nothing confirmed that a browser shows it.
    Started,
    /// It could not be started, or it exited with an error: nothing was opened.
    Failed(String),
}

/// Start the opener with no input and its output and errors discarded: an error message of `xdg-open` or `gio` repeats the
/// address; it carries no credential, but the person's terminal and the launcher's own log are not the place for it either.
pub fn spawn_quiet(cmd: &mut std::process::Command) -> std::io::Result<std::process::Child> {
    use std::process::Stdio;
    cmd.stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null()).spawn()
}

/// Wait up to `wait` for a started opener and say what it reported. A child still running is left to finish on a
/// background thread (it is reaped there, never killed: it may be the user's browser).
pub fn wait_opener(mut child: std::process::Child, wait: Duration) -> Opened {
    let end = std::time::Instant::now() + wait;
    loop {
        match child.try_wait() {
            Ok(Some(status)) if status.success() => return Opened::Confirmed,
            Ok(Some(status)) => return Opened::Failed(exit_reason(status)),
            Ok(None) if std::time::Instant::now() >= end => {
                std::thread::spawn(move || {
                    let _ = child.wait();
                });
                return Opened::Started;
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(25)),
            Err(e) => return Opened::Failed(format!("its state could not be read ({})", e.kind())),
        }
    }
}

/// Start `cmd` quietly and wait for its answer (`spawn_quiet`, `wait_opener`).
pub fn run_opener(mut cmd: std::process::Command, wait: Duration) -> Opened {
    match spawn_quiet(&mut cmd) {
        Ok(child) => wait_opener(child, wait),
        Err(e) => Opened::Failed(format!("the program that opens it could not be started ({})", e.kind())),
    }
}

/// A person-readable reason for an opener's failure, from its exit status (the `xdg-open` codes where they apply).
fn exit_reason(status: std::process::ExitStatus) -> String {
    match status.code() {
        Some(2) => "the opener could not find what it was asked to open (exit status 2)".to_string(),
        Some(3) => "no program that opens web pages was found (exit status 3)".to_string(),
        Some(4) => "the desktop could not open it (exit status 4)".to_string(),
        Some(c) => format!("the opener reported an error (exit status {c})"),
        None => "the opener stopped unexpectedly".to_string(),
    }
}

/// Mac App Store flavour (cargo feature `mas`, macOS only; docs/LOCAL_API_SECURITY.md section 4.3.1). Inside the App
/// Sandbox the redirect file above would sit in the app's own container, which the browser (another app) may not read,
/// and "App Data" privacy protection may block it. So this flavour writes no file and spawns no process: it hands the
/// URL to LaunchServices (`NSWorkspace openURL:`), which passes it to the user's default browser as an Apple Event, not
/// on any command line. The transaction id stays in the fragment, which the browser never sends to a server.
#[cfg(all(feature = "mas", target_os = "macos"))]
pub mod launch_services {
    use objc2_app_kit::NSWorkspace;
    use objc2_foundation::{NSString, NSURL};

    /// Open `url` with the user's default handler for its scheme. Only `http://` and `https://` URLs are opened.
    pub fn open_url(url: &str) -> Result<(), String> {
        let lower = url.to_ascii_lowercase();
        if !(lower.starts_with("http://") || lower.starts_with("https://")) {
            return Err("refusing to open a URL that is not http or https".to_string());
        }
        let u = NSURL::URLWithString(&NSString::from_str(url)).ok_or_else(|| "not a valid URL".to_string())?;
        if NSWorkspace::sharedWorkspace().openURL(&u) {
            Ok(())
        } else {
            Err("the system did not open the browser".to_string())
        }
    }

    /// The launch URL of the control plane: refused unless `launch_url_ok` (loopback http, inert characters only).
    pub fn open_launch_url(url: &str) -> Result<(), String> {
        if !super::launch_url_ok(url) {
            return Err("refusing to open an unexpected launch URL".to_string());
        }
        open_url(url)
    }
}

/// Windows only: on a brand-new machine, `cmd /C start "" <file>` resolves to Microsoft Edge, and this
/// is the first time Edge has ever run — its First Run Experience ("Make Microsoft Edge your own") takes
/// over the whole window instead of ever showing the handed-off page (found and reproduced with a real
/// screenshot during Microsoft Store S-A readiness testing; see PR history). `--no-first-run` is the
/// documented Chromium switch that skips ONLY that onboarding UI — no security feature (SmartScreen,
/// sandboxing, update checks) is affected, and it only ever applies to this one process we spawn, not to
/// any registry policy or other launch of the browser. We resolve the user's actual default handler via
/// the same mechanism Windows itself uses (HKCU UserChoice -> ProgId -> HKCR shell\open\command) rather
/// than assuming Edge, so a user who has already chosen a different Chromium browser (or a non-Chromium
/// one) is handled correctly too. The argv still carries only the file path and non-secret flags, same
/// security property as `opener_command` above (SR-01).
#[cfg(windows)]
pub mod windows_chromium {
    use std::ffi::{OsStr, OsString};
    use std::os::windows::ffi::{OsStrExt, OsStringExt};
    use std::path::{Path, PathBuf};
    use std::ptr::null_mut;

    use windows_sys::Win32::System::Registry::{
        RegCloseKey, RegOpenKeyExW, RegQueryValueExW, HKEY, HKEY_CLASSES_ROOT, HKEY_CURRENT_USER,
        KEY_READ, REG_EXPAND_SZ, REG_SZ,
    };

    fn wide(s: &str) -> Vec<u16> {
        OsStr::new(s).encode_wide().chain(std::iter::once(0)).collect()
    }

    /// Read a REG_SZ/REG_EXPAND_SZ string value from `hkey\subkey\value_name` (empty name = default value).
    fn read_string_value(hkey: HKEY, subkey: &str, value_name: &str) -> Option<String> {
        unsafe {
            let mut opened: HKEY = null_mut();
            if RegOpenKeyExW(hkey, wide(subkey).as_ptr(), 0, KEY_READ, &mut opened) != 0 {
                return None;
            }
            let value_w = wide(value_name);
            let value_ptr = if value_name.is_empty() { null_mut() } else { value_w.as_ptr() as *mut u16 };
            let mut kind: u32 = 0;
            let mut size: u32 = 0;
            let probe = RegQueryValueExW(opened, value_ptr, null_mut(), &mut kind, null_mut(), &mut size);
            if probe != 0 || (kind != REG_SZ && kind != REG_EXPAND_SZ) || size == 0 {
                RegCloseKey(opened);
                return None;
            }
            let mut buf: Vec<u16> = vec![0u16; size as usize / 2 + 1];
            let mut size2 = size;
            let status =
                RegQueryValueExW(opened, value_ptr, null_mut(), null_mut(), buf.as_mut_ptr() as *mut u8, &mut size2);
            RegCloseKey(opened);
            if status != 0 {
                return None;
            }
            let len = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
            Some(OsString::from_wide(&buf[..len]).to_string_lossy().into_owned())
        }
    }

    fn default_http_command() -> Option<String> {
        let prog_id = read_string_value(
            HKEY_CURRENT_USER,
            r"SOFTWARE\Microsoft\Windows\Shell\Associations\UrlAssociations\http\UserChoice",
            "ProgId",
        )?;
        read_string_value(HKEY_CLASSES_ROOT, &format!(r"{prog_id}\shell\open\command"), "")
    }

    /// Extract the executable path from a shell `shell\open\command` string (`"C:\...\x.exe" %1` or
    /// `C:\...\x.exe %1` unquoted).
    fn extract_exe_path(command: &str) -> Option<String> {
        let command = command.trim();
        if let Some(rest) = command.strip_prefix('"') {
            rest.find('"').map(|end| rest[..end].to_string())
        } else {
            command.split_whitespace().next().map(str::to_string)
        }
    }

    const CHROMIUM_EXES: &[&str] =
        &["msedge.exe", "chrome.exe", "brave.exe", "vivaldi.exe", "opera.exe", "chromium.exe"];

    /// The user's default browser's executable, only if it's a known Chromium-based one; `None` for any
    /// other browser or on any resolution failure (the caller then falls back to `opener_command`'s
    /// normal `cmd /C start`, unchanged).
    pub fn default_browser_exe_if_chromium() -> Option<PathBuf> {
        let command = default_http_command()?;
        let exe = extract_exe_path(&command)?;
        let path = PathBuf::from(&exe);
        let name = path.file_name()?.to_str()?.to_ascii_lowercase();
        CHROMIUM_EXES.contains(&name.as_str()).then_some(path)
    }

    /// `(exe, args)` to spawn directly instead of going through `cmd /C start`, or `None` to fall back.
    pub fn override_command(path: &Path) -> Option<(PathBuf, Vec<OsString>)> {
        let exe = default_browser_exe_if_chromium()?;
        Some((
            exe,
            vec!["--no-first-run".into(), "--no-default-browser-check".into(), path.as_os_str().to_owned()],
        ))
    }
}

/// Create (or tighten) the private directory. Unix: mode 0700, must be a real directory (not a
/// symlink) owned by the current user. Windows: the per-user directory under %LOCALAPPDATA% inherits
/// the default user-only ACL.
pub fn ensure_private_dir(dir: &Path) -> std::io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::{DirBuilderExt, MetadataExt, PermissionsExt};
        std::fs::DirBuilder::new().recursive(true).mode(0o700).create(dir)?;
        let md = std::fs::symlink_metadata(dir)?;
        if !md.is_dir() {
            return Err(std::io::Error::other("launch directory is not a plain directory"));
        }
        if md.uid() != unsafe { libc::geteuid() } {
            return Err(std::io::Error::other("launch directory is owned by another user"));
        }
        if md.mode() & 0o077 != 0 {
            std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o700))?;
        }
        Ok(())
    }
    #[cfg(not(unix))]
    {
        std::fs::create_dir_all(dir)
    }
}

fn random_name() -> std::io::Result<String> {
    let mut b = [0u8; 16];
    getrandom::fill(&mut b).map_err(|_| std::io::Error::other("no system randomness"))?;
    let hex: String = b.iter().map(|x| format!("{x:02x}")).collect();
    Ok(format!("{PREFIX}{hex}{SUFFIX}"))
}

/// Remove redirect files of this launcher older than STALE_AFTER (leftovers of a crash).
pub fn sweep_stale(dir: &Path) {
    let Ok(rd) = std::fs::read_dir(dir) else { return };
    for e in rd.flatten() {
        let name = e.file_name();
        let name = name.to_string_lossy();
        if !(name.starts_with(PREFIX) && name.ends_with(SUFFIX)) {
            continue;
        }
        let old = e
            .metadata()
            .and_then(|m| m.modified())
            .ok()
            .and_then(|t| SystemTime::now().duration_since(t).ok())
            .is_some_and(|age| age > STALE_AFTER);
        if old {
            let _ = std::fs::remove_file(e.path());
        }
    }
}

/// A linked app's address (the Apps view's Open, default flavour): exactly what `linked_apps::parse` normalises to, and
/// every character inert in an HTML attribute, a JavaScript string literal and a URL (letters, digits and `-._~:/%[]`). It
/// carries no credential: `parse` refuses a user name, a password, a query and a fragment.
pub fn link_url_ok(url: &str) -> bool {
    url.len() <= crate::linked_apps::MAX_URL
        && url.bytes().all(|c| c.is_ascii_alphanumeric() || b"-._~:/%[]".contains(&c))
        && crate::linked_apps::parse(url).is_ok_and(|a| a.url() == url)
}

/// The redirect page for a linked app's address (see `link_url_ok`). The default flavour opens a linked app the way it opens
/// the UI: on macOS and Windows the OS opener gets only the path of this private file, never the address itself on a command
/// line (on Linux it gets the address: `url_opener_command`).
pub fn link_redirect_html(url: &str) -> Result<String, &'static str> {
    if !link_url_ok(url) {
        return Err("refusing to write a redirect page for an unexpected address");
    }
    Ok(format!(
        "<!doctype html>\n<html><head><meta charset=\"utf-8\">\n\
         <meta name=\"referrer\" content=\"no-referrer\">\n\
         <meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; script-src 'unsafe-inline'\">\n\
         <title>Opening an app</title>\n\
         <noscript><meta http-equiv=\"refresh\" content=\"0;url={url}\"></noscript>\n\
         </head><body><p>Opening&hellip;</p>\n\
         <script>location.replace(\"{url}\");</script>\n\
         </body></html>\n"
    ))
}

/// Write the redirect page for a linked app's address into `dir` (see `write_redirect`).
pub fn write_link_redirect(dir: &Path, url: &str) -> std::io::Result<PathBuf> {
    let html = link_redirect_html(url).map_err(std::io::Error::other)?;
    write_page(dir, &html)
}

/// Write the redirect page for `url` into `dir` (created private if needed) and return its path. The
/// file is created exclusively (never follows a pre-planted name or symlink), mode 0600 on Unix.
pub fn write_redirect(dir: &Path, url: &str) -> std::io::Result<PathBuf> {
    let html = redirect_html(url).map_err(std::io::Error::other)?;
    write_page(dir, &html)
}

fn write_page(dir: &Path, html: &str) -> std::io::Result<PathBuf> {
    ensure_private_dir(dir)?;
    sweep_stale(dir);
    let path = dir.join(random_name()?);
    let mut opts = std::fs::OpenOptions::new();
    opts.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600);
    }
    let mut f = opts.open(&path)?;
    f.write_all(html.as_bytes())?;
    f.flush()?;
    pending().push(path.clone());
    Ok(path)
}

/// Delete `path` now and forget it.
pub fn remove(path: &Path) {
    let _ = std::fs::remove_file(path);
    pending().retain(|p| p != path);
}

/// Delete `path` after `delay` on a background thread (the transaction is over by then anyway).
pub fn remove_after(path: PathBuf, delay: Duration) {
    std::thread::spawn(move || {
        std::thread::sleep(delay);
        remove(&path);
    });
}

/// Delete every redirect file this process wrote (called on exit).
pub fn cleanup_all() {
    let files: Vec<PathBuf> = std::mem::take(&mut *pending());
    for f in files {
        let _ = std::fs::remove_file(f);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const URL: &str = "http://127.0.0.1:50123/#tx=AbCdEfGhIjKlMnOpQrStUvWxYz0123456789-_AbCdE";

    fn tmp_dir(tag: &str) -> PathBuf {
        let mut r = [0u8; 6];
        getrandom::fill(&mut r).unwrap();
        let n: String = r.iter().map(|b| format!("{b:02x}")).collect();
        std::env::temp_dir().join(format!("rdo-opener-test-{tag}-{n}"))
    }

    #[test]
    fn opener_argv_carries_only_the_file_path_no_code_no_secret() {
        let p = Path::new("/home/u/.cache/app/launch/open-0123.html");
        let (prog, args) = opener_command(p);
        let joined = format!("{prog} {}", args.iter().map(|a| a.to_string_lossy()).collect::<Vec<_>>().join(" "));
        assert!(joined.contains("open-0123.html"));
        assert!(!joined.contains("tx="), "{joined}");
        assert!(!joined.contains("http"), "no URL at all on the command line: {joined}");
        assert!(!joined.contains('#'));
    }

    #[test]
    fn redirect_page_keeps_the_fragment_and_is_inert() {
        let h = redirect_html(URL).unwrap();
        assert!(h.contains(&format!("location.replace(\"{URL}\")")), "JS redirect keeps the full URL with the fragment");
        assert!(h.contains(&format!("<noscript><meta http-equiv=\"refresh\" content=\"0;url={URL}\"></noscript>")));
        assert!(h.contains("no-referrer") && h.contains("default-src 'none'"));
        assert_eq!(h.matches(URL).count(), 2);
    }

    #[test]
    fn redirect_page_refuses_urls_that_could_break_out_of_the_markup() {
        for bad in [
            "http://127.0.0.1:1/#tx=a\"+alert(1)+\"",
            "http://127.0.0.1:1/#tx=a'b",
            "http://127.0.0.1:1/#tx=<script>",
            "http://127.0.0.1:1/#tx=a b",
            "http://127.0.0.1:1/#tx=a\\b",
            "https://evil.example/#tx=abc",
            "http://evil.example/#tx=abc",
            "javascript:alert(1)",
            "file:///etc/passwd",
        ] {
            assert!(redirect_html(bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn a_linked_app_page_takes_only_a_canonical_address_of_inert_characters() {
        for good in ["http://127.0.0.1:8080", "https://apps.example.invalid/revenue"] {
            assert!(link_url_ok(good), "{good}");
            let h = link_redirect_html(good).unwrap();
            assert!(h.contains(&format!("location.replace(\"{good}\")")) && h.matches(good).count() == 2);
            assert!(h.contains("no-referrer") && h.contains("default-src 'none'"));
        }
        for bad in [
            "http://127.0.0.1:8080/",                  // not the form the launcher stores (it would be rebuilt)
            "http://192.0.2.10:8080",                   // plain http beyond this computer and private networks
            "https://apps.example.invalid/a\"+alert(1)+\"",
            "https://apps.example.invalid/a'b",
            "https://apps.example.invalid/<script>",
            "https://apps.example.invalid/a;url=x",
            "https://apps.example.invalid/?q=1",
            "https://apps.example.invalid/#x",
            "https://user:pw@apps.example.invalid",
            "http://apps.example.invalid",              // plain http to the internet
            "javascript:alert(1)",
            "file:///etc/passwd",
        ] {
            assert!(!link_url_ok(bad) && link_redirect_html(bad).is_err(), "{bad}");
        }
    }

    #[cfg(unix)]
    #[test]
    fn file_is_0600_in_a_0700_directory_and_removable() {
        use std::os::unix::fs::PermissionsExt;
        let dir = tmp_dir("modes");
        let p = write_redirect(&dir, URL).unwrap();
        assert_eq!(std::fs::metadata(&dir).unwrap().permissions().mode() & 0o777, 0o700);
        assert_eq!(std::fs::metadata(&p).unwrap().permissions().mode() & 0o777, 0o600);
        assert!(std::fs::read_to_string(&p).unwrap().contains("#tx="));
        remove(&p);
        assert!(!p.exists());
        std::fs::remove_dir(&dir).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn a_too_open_existing_directory_is_tightened_and_a_symlink_is_refused() {
        use std::os::unix::fs::PermissionsExt;
        let dir = tmp_dir("loose");
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o755)).unwrap();
        ensure_private_dir(&dir).unwrap();
        assert_eq!(std::fs::metadata(&dir).unwrap().permissions().mode() & 0o777, 0o700);
        std::fs::remove_dir(&dir).unwrap();

        let target = tmp_dir("target");
        std::fs::create_dir_all(&target).unwrap();
        let link = tmp_dir("link");
        std::os::unix::fs::symlink(&target, &link).unwrap();
        assert!(ensure_private_dir(&link).is_err(), "a symlinked launch directory is not trusted");
        assert!(write_redirect(&link, URL).is_err());
        std::fs::remove_file(&link).unwrap();
        std::fs::remove_dir(&target).unwrap();
    }

    #[test]
    fn files_never_collide_and_never_overwrite() {
        let dir = tmp_dir("names");
        let a = write_redirect(&dir, URL).unwrap();
        let b = write_redirect(&dir, URL).unwrap();
        assert_ne!(a, b);
        remove(&a);
        remove(&b);
        std::fs::remove_dir(&dir).unwrap();
    }

    #[test]
    fn cleanup_all_and_timers_remove_files() {
        let dir = tmp_dir("cleanup");
        let a = write_redirect(&dir, URL).unwrap();
        let b = write_redirect(&dir, URL).unwrap();
        remove_after(a.clone(), Duration::from_millis(100));
        let end = std::time::Instant::now() + Duration::from_secs(3);
        while a.exists() && std::time::Instant::now() < end {
            std::thread::sleep(Duration::from_millis(20));
        }
        assert!(!a.exists(), "timer removed the file");
        assert!(b.exists());
        cleanup_all(); // exit hook
        assert!(!b.exists(), "exit hook removed the remaining file");
        std::fs::remove_dir(&dir).unwrap();
    }

    #[test]
    fn stale_files_are_swept_but_other_files_are_left() {
        let dir = tmp_dir("sweep");
        ensure_private_dir(&dir).unwrap();
        let old = dir.join(format!("{PREFIX}old{SUFFIX}"));
        let other = dir.join("notes.txt");
        std::fs::write(&old, "x").unwrap();
        std::fs::write(&other, "x").unwrap();
        let t = SystemTime::now() - Duration::from_secs(3600);
        std::fs::File::options().write(true).open(&old).unwrap().set_modified(t).unwrap();
        sweep_stale(&dir);
        assert!(!old.exists() && other.exists());
        std::fs::remove_file(&other).unwrap();
        std::fs::remove_dir(&dir).unwrap();
    }

    /// The review's attack (scripts/40_argv_launch_code.py) against THIS opener: a stand-in process
    /// carries exactly the argv the launcher would give the OS opener and lives long enough for a poller
    /// to read it; the poller looks for a launch URL/code in every process's argv and must find none.
    #[cfg(unix)]
    #[test]
    fn a_ps_poller_finds_no_code_in_the_openers_argv() {
        let dir = tmp_dir("ps");
        let p = write_redirect(&dir, URL).unwrap();
        let (_prog, args) = opener_command(&p);
        // stand-in for `open <path>`: same argv shape; it lives until the poller has seen it (at most 30 s), so a loaded
        // machine where one `ps` takes long cannot make the poller miss it
        let mut live = std::process::Command::new("sh")
            .arg("-c")
            // short sleeps, so killing `sh` by its handle leaves no `sleep` behind for long (review nit on F10)
            .arg("i=0; while [ $i -lt 300 ]; do sleep 0.1; i=$((i+1)); done")
            .arg("stand-in-opener")
            .args(&args)
            .spawn()
            .unwrap();
        let mut seen = String::new();
        let end = std::time::Instant::now() + Duration::from_secs(10);
        while std::time::Instant::now() < end {
            let out = std::process::Command::new("ps").args(["-axww", "-o", "args="]).output().unwrap();
            seen.push_str(&String::from_utf8_lossy(&out.stdout));
            if seen.contains("stand-in-opener") {
                break;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        let _ = live.kill(); // our own child, by its handle
        let _ = live.wait();
        assert!(seen.contains("stand-in-opener"), "the poller did see the stand-in's argv");
        assert!(seen.contains(p.to_str().unwrap()), "...including the file path");
        assert!(!seen.contains("#tx=AbCdEfGh") && !seen.contains(&URL[URL.find('#').unwrap()..]), "but no code");
        remove(&p);
        std::fs::remove_dir(&dir).unwrap();
    }

    /// SNAP-B1: on Linux the browser gets the loopback URL itself, never a file it may not be allowed to read; inside a snap it
    /// goes to snapd's opener by absolute path, so nothing the snap stages can stand in for it.
    #[test]
    fn linux_hands_the_browser_the_loopback_url_and_a_snap_hands_it_to_snapd() {
        assert_eq!(OPENS_URL_DIRECTLY, cfg!(target_os = "linux"));
        let (prog, args) = url_opener_command(URL, true, false).unwrap();
        assert_eq!((prog, args), ("xdg-open", vec![OsString::from(URL)]));
        let (prog, args) = url_opener_command(URL, true, true).unwrap();
        assert_eq!((prog, args), ("/usr/bin/snapctl", vec![OsString::from("user-open"), OsString::from(URL)]));
        let link = "https://apps.example.invalid/revenue";
        assert_eq!(url_opener_command(link, false, false).unwrap().1, vec![OsString::from(link)]);
        // the shape must match the kind of open: a launch URL is never opened as a link, nor a link as a launch URL
        assert!(url_opener_command(URL, false, false).is_err() && url_opener_command(link, true, false).is_err());
        for bad in [
            "/home/u/.cache/app/launch/open-0123.html", // a file: the confined default browser may not read it
            "file:///home/u/.cache/app/launch/open-0123.html",
            "--help",
            "-x",
            "javascript:alert(1)",
            "http://evil.example/#tx=abc",
            "http://127.0.0.1:1/#tx=a b",
            "",
        ] {
            for (launch, snap) in [(true, false), (true, true), (false, false), (false, true)] {
                assert!(url_opener_command(bad, launch, snap).is_err(), "{bad}");
            }
        }
    }

    /// Review of #1246: only this app's own snap uses snapd's opener. A launcher started from another snap's terminal
    /// inherits that snap's `$SNAP` (and its `$SNAP_NAME`), and must still use `xdg-open`.
    #[test]
    fn only_this_apps_own_snap_counts_as_inside_a_snap() {
        use std::ffi::OsStr;
        let snap = Some(OsStr::new("/snap/railsapps/x2"));
        let ours = Some(Path::new("/snap/railsapps/x2/usr/bin/redevops-launcher"));
        let deb = Some(Path::new("/usr/bin/redevops-launcher"));
        assert!(in_own_snap(snap, Some(OsStr::new("railsapps")), ours));
        assert!(in_own_snap(snap, Some(OsStr::new("railsapps")), None), "the name alone");
        assert!(in_own_snap(snap, None, ours), "the executable under $SNAP alone");
        let code = Some(OsStr::new("/snap/code/180"));
        assert!(!in_own_snap(code, Some(OsStr::new("code")), deb), "VS Code's snap terminal, deb launcher");
        assert!(!in_own_snap(code, None, deb));
        assert!(!in_own_snap(None, Some(OsStr::new("railsapps")), ours), "no $SNAP at all");
        assert!(!in_own_snap(Some(OsStr::new("")), Some(OsStr::new("railsapps")), ours));
        assert!(!in_own_snap(Some(OsStr::new("/snap/railsapps/x2")), Some(OsStr::new("railsappsX")),
            Some(Path::new("/snap/railsapps/x20/usr/bin/redevops-launcher"))), "a path prefix is not a parent directory");
    }

    #[cfg(unix)]
    fn sh(script: &str) -> std::process::Command {
        let mut c = std::process::Command::new("sh");
        c.arg("-c").arg(script);
        c
    }

    /// "Opened in your browser" only when the opener said so: success, an error exit, a crash, no such program, and an
    /// opener that is still running (it runs the browser itself) are told apart.
    #[cfg(unix)]
    #[test]
    fn the_openers_answer_is_reported_not_assumed() {
        assert_eq!(run_opener(sh("exit 0"), Duration::from_secs(5)), Opened::Confirmed);
        match run_opener(sh("exit 4"), Duration::from_secs(5)) {
            Opened::Failed(why) => assert!(why.contains("exit status 4"), "{why}"),
            other => panic!("{other:?}"),
        }
        match run_opener(sh("exit 3"), Duration::from_secs(5)) {
            Opened::Failed(why) => assert!(why.contains("no program that opens web pages"), "{why}"),
            other => panic!("{other:?}"),
        }
        match run_opener(sh("kill -ABRT $$"), Duration::from_secs(5)) {
            // `gio open` without a desktop portal inside a snap aborted (SNAP-B1): that is a failure, not an open
            Opened::Failed(why) => assert!(why.contains("stopped unexpectedly"), "{why}"),
            other => panic!("{other:?}"),
        }
        match run_opener(std::process::Command::new("/nonexistent/opener-for-test"), Duration::from_secs(5)) {
            Opened::Failed(why) => assert!(why.contains("could not be started"), "{why}"),
            other => panic!("{other:?}"),
        }
        let t0 = std::time::Instant::now();
        assert_eq!(run_opener(sh("sleep 3"), Duration::from_millis(300)), Opened::Started);
        assert!(t0.elapsed() < Duration::from_secs(2), "the wait is bounded: {:?}", t0.elapsed());
    }

    /// The opener's output and errors go nowhere: `xdg-open` / `gio` repeat the address in their messages, and
    /// the launcher's own output may be a log (the user journal for a desktop launch).
    #[cfg(unix)]
    #[test]
    fn the_openers_input_output_and_errors_are_discarded() {
        let r = run_opener(
            sh("[ /dev/stdin -ef /dev/null ] && [ /dev/stdout -ef /dev/null ] && [ /dev/stderr -ef /dev/null ]"),
            Duration::from_secs(5),
        );
        assert_eq!(r, Opened::Confirmed);
    }

    /// Emit a real redirect page for an out-of-process browser check:
    /// `RDO_REDIRECT_OUT=<file> RDO_REDIRECT_URL=<url> cargo test emit_redirect_page -- --ignored`.
    #[test]
    #[ignore]
    fn emit_redirect_page_for_browser_check() {
        let (Ok(out), Ok(url)) = (std::env::var("RDO_REDIRECT_OUT"), std::env::var("RDO_REDIRECT_URL")) else {
            return; // helper only: needs both variables
        };
        std::fs::write(out, redirect_html(&url).unwrap()).unwrap();
    }

    #[test]
    fn the_launch_url_check_is_the_one_the_redirect_page_uses() {
        assert!(launch_url_ok(URL));
        for bad in ["http://127.0.0.1:1/#tx=a%22b", "http://127.0.0.1:1/?lc=a&b=c", "https://127.0.0.1:1/#tx=a", "http://localhost:1/#tx=a", "http://127.0.0.1.example.invalid/#tx=a"] {
            assert!(!launch_url_ok(bad), "{bad}");
        }
    }

    /// Security review of #1146, I-1: only the exact shape `capability::launch_url` builds passes.
    #[test]
    fn the_launch_url_check_rebuilds_the_url_from_its_parts_and_pins_port_shape_and_code() {
        let code = "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789-_AbCdE";
        // what capability::launch_url builds
        for port in [1u16, 80, 50123, 65535] {
            for base in ["", "/app", "/a/b-c_d.e~f"] {
                let u = format!("http://127.0.0.1:{port}{base}/#tx={code}");
                assert!(launch_url_ok(&u), "{u}");
                assert_eq!(launch_url_parts(&u), Some((port, base, code)));
            }
        }
        assert!(launch_url_ok(&format!("http://127.0.0.1:1/#tx={}", "a".repeat(16))), "shortest id");
        assert!(launch_url_ok(&format!("http://127.0.0.1:1/#tx={}", "a".repeat(64))), "longest id");
        for bad in [
            format!("http://127.0.0.1:/#tx={code}"),                 // empty port (would become 80)
            format!("http://127.0.0.1:0/#tx={code}"),                // port 0
            format!("http://127.0.0.1:65536/#tx={code}"),            // past u16
            format!("http://127.0.0.1:99999/#tx={code}"),
            format!("http://127.0.0.1:050123/#tx={code}"),           // leading zero: not what launch_url writes
            format!("http://127.0.0.1:+1/#tx={code}"),
            format!("http://127.0.0.1:80.example.invalid/#tx={code}"),
            format!("http://127.0.0.1://example.invalid/#tx={code}"),
            format!("http://127.0.0.1:1//#tx={code}"),               // base path "/" and "//"
            format!("http://127.0.0.1:1/app//#tx={code}"),
            format!("http://127.0.0.1:1/app/#tx={code}#x"),          // a second '#'
            format!("http://127.0.0.1:1/app/#tx={code}#tx={code}"),
            format!("http://127.0.0.1:1/#tx={}", "a".repeat(15)),    // id too short
            format!("http://127.0.0.1:1/#tx={}", "a".repeat(65)),    // id too long
            format!("http://127.0.0.1:1/#tx={}=", &code[..42]),      // padding is not base64url
            format!("http://127.0.0.1:1/#xx={code}"),                // no #tx=
            "http://127.0.0.1:1/".to_string(),
            "http://127.0.0.1:1".to_string(),
            format!("http://127.0.0.1:1/#tx={code}/"),
            format!("http://127.0.0.1:1/a@example.invalid/#tx={code}"),
            format!("http://127.0.0.1:1/a\\b/#tx={code}"),
            format!("http://192.0.2.1:1/#tx={code}"),
            format!("http://127.0.0.1:1/{}/#tx={code}", "a".repeat(128)), // base path over 128 characters
        ] {
            assert!(!launch_url_ok(&bad), "{bad}");
            assert!(redirect_html(&bad).is_err(), "{bad}");
        }
    }

    /// macOS / Windows default flavour, against the REAL opener and the REAL default browser (the path `main.rs::open_address`
    /// takes there): a redirect page for a launch-shaped URL with a dummy code, pointing at a throwaway local server, is handed to
    /// `open` (macOS) / `cmd /C start` (Windows) through `run_opener`. The opener must report success, and the browser must
    /// arrive at the server without the fragment. It opens a browser tab, so it is ignored; run it by hand:
    /// `cargo test redirect_open_is_confirmed_by_the_real_opener -- --ignored --nocapture`.
    #[cfg(any(target_os = "macos", windows))]
    #[test]
    #[ignore]
    fn redirect_open_is_confirmed_by_the_real_opener_and_the_browser_arrives() {
        use std::io::Read;
        let mut r = [0u8; 16];
        getrandom::fill(&mut r).unwrap();
        let code: String = r.iter().map(|b| format!("{b:02x}")).collect();
        let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = l.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            l.set_nonblocking(true).unwrap();
            let end = std::time::Instant::now() + Duration::from_secs(20);
            let mut first = String::new();
            while std::time::Instant::now() < end && first.is_empty() {
                if let Ok((mut c, _)) = l.accept() {
                    c.set_nonblocking(false).unwrap();
                    c.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
                    let mut b = [0u8; 4096];
                    let n = c.read(&mut b).unwrap_or(0);
                    first = String::from_utf8_lossy(&b[..n]).lines().next().unwrap_or("").to_string();
                    let _ = c.write_all(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 31\r\nConnection: close\r\n\r\nlaunch test page: close the tab");
                } else {
                    std::thread::sleep(Duration::from_millis(20));
                }
            }
            first
        });
        let dir = tmp_dir("real-open");
        let file = write_redirect(&dir, &format!("http://127.0.0.1:{port}/#tx={code}")).unwrap();
        let (prog, args) = opener_command(&file);
        let mut cmd = std::process::Command::new(prog);
        cmd.args(args);
        let t0 = std::time::Instant::now();
        let opened = run_opener(cmd, OPENER_WAIT);
        let took = t0.elapsed();
        let first = server.join().unwrap();
        remove(&file);
        let _ = std::fs::remove_dir(&dir);
        eprintln!("opener: {opened:?} after {took:?}; browser request line: {first:?}");
        assert_eq!(opened, Opened::Confirmed, "the real opener reported success");
        assert!(took < OPENER_WAIT, "and answered within the wait: {took:?}");
        assert!(first.starts_with("GET / HTTP/1."), "the browser arrived at the URL: {first:?}");
        assert!(!first.contains(&code), "the fragment is never sent to the server");
    }

    /// M3 (mas flavour), against the REAL LaunchServices: a launch-shaped URL with a dummy code pointing at a throwaway local
    /// server is handed to `NSWorkspace openURL:` while a poller reads every process's argv. The code must appear in no argv,
    /// and the browser's request must not carry it (the fragment is not sent). It opens a tab in the default browser, so it is
    /// ignored; run it by hand: `cargo test --features mas launch_services_ -- --ignored --nocapture`.
    #[cfg(all(feature = "mas", target_os = "macos"))]
    #[test]
    #[ignore]
    fn launch_services_open_puts_the_code_in_no_argv_and_the_browser_does_not_send_it() {
        use std::io::Read;
        let mut r = [0u8; 16];
        getrandom::fill(&mut r).unwrap();
        let code: String = r.iter().map(|b| format!("{b:02x}")).collect();
        let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = l.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            l.set_nonblocking(true).unwrap();
            let end = std::time::Instant::now() + Duration::from_secs(15);
            let mut first = String::new();
            while std::time::Instant::now() < end && first.is_empty() {
                if let Ok((mut c, _)) = l.accept() {
                    c.set_nonblocking(false).unwrap();
                    c.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
                    let mut b = [0u8; 4096];
                    let n = c.read(&mut b).unwrap_or(0);
                    first = String::from_utf8_lossy(&b[..n]).lines().next().unwrap_or("").to_string();
                    let _ = c.write_all(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 31\r\nConnection: close\r\n\r\nlaunch test page: close the tab");
                } else {
                    std::thread::sleep(Duration::from_millis(20));
                }
            }
            first
        });
        let needle = code.clone();
        let poller = std::thread::spawn(move || {
            let end = std::time::Instant::now() + Duration::from_secs(8);
            let mut polls = 0;
            while std::time::Instant::now() < end {
                let out = std::process::Command::new("ps").args(["-axww", "-o", "args="]).output().unwrap();
                polls += 1;
                if String::from_utf8_lossy(&out.stdout).contains(&needle) {
                    return Err(polls);
                }
                std::thread::sleep(Duration::from_millis(10));
            }
            Ok(polls)
        });
        let url = format!("http://127.0.0.1:{port}/#tx={code}");
        launch_services::open_launch_url(&url).expect("LaunchServices opened the URL");
        let polls = poller.join().unwrap();
        let first = server.join().unwrap();
        eprintln!("ps polls: {polls:?}; browser request line: {first:?}");
        assert!(polls.is_ok(), "the launch code was seen in a process's argv");
        assert!(first.starts_with("GET / HTTP/1."), "the browser arrived at the URL: {first:?}");
        assert!(!first.contains(&code), "the fragment is never sent to the server");
    }
}
