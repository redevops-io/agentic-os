// The connected-client Apps view of the Mac App Store flavour (cargo feature `mas`).
//
// The sandboxed Store build cannot run Docker, so it never starts or stops the business apps. It shows the apps
// wherever they already run (started from the DMG build or Docker on this Mac, or a hosted deployment): one row per
// app, with an address the user can change, a status read from the app's own `GET <address>/health` and a button that
// opens the address in the browser.
//
// `/health` is the existing liveness endpoint of every agent (apps/_route_table.py: PUBLIC, "liveness only: {status,
// a connectivity boolean per backend}, no business data"; app_kit/suite_server.py; deploy/apps/README.md "Verify"), and
// the console answers it too. Nothing new is added to any app. The probe sends no credential and no cookie, follows no
// redirect on plain http, reads at most MAX_BODY bytes, and shows only a fixed sentence (never text from the answer).
//
// The default addresses are the ports deploy/apps/compose.yml and its README use (console 8080, agents 8220-8232). The
// compose file publishes only the console's port on the host; an agent row answers once its port is published or the
// row points at where the agent is reachable (README "Verify" loop).
//
// Compiled for the mas flavour and for the unit tests of both flavours (`#[cfg(any(feature = "mas", test))]`).

use std::collections::BTreeMap;
use std::io::{Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::path::Path;
use std::time::{Duration, Instant};

/// One app of the view: a stable id, a label, and the address used until the user sets another.
#[derive(serde::Serialize)]
pub struct LinkedApp {
    pub id: &'static str,
    pub label: &'static str,
    pub default_url: &'static str,
}

pub const LINKED_APPS: &[LinkedApp] = &[
    LinkedApp { id: "console", label: "Operating console — a tile per business system", default_url: "http://127.0.0.1:8080" },
    LinkedApp { id: "revenue", label: "Revenue — prospecting + next-best-action over Twenty CRM", default_url: "http://127.0.0.1:8220" },
    LinkedApp { id: "intelligence", label: "Intelligence — growth + BI + market-radar over Metabase", default_url: "http://127.0.0.1:8221" },
    LinkedApp { id: "content", label: "Content — content engine over Postiz", default_url: "http://127.0.0.1:8222" },
    LinkedApp { id: "finance", label: "Finance — billing + books financial-ops loop", default_url: "http://127.0.0.1:8231" },
    LinkedApp { id: "customer-success", label: "Customer Success — support + guide + lifecycle missions", default_url: "http://127.0.0.1:8232" },
    LinkedApp { id: "security-compliance", label: "Security & Compliance — multi-representation KYC + controls", default_url: "http://127.0.0.1:8230" },
];

/// The file in the app's config directory (inside the container in the sandbox) that keeps the user's addresses.
pub const CONFIG_FILE: &str = "linked-apps.json";
/// Longest address accepted.
pub const MAX_URL: usize = 300;
/// Per-app budget of one status probe (connect + request + answer).
pub const PROBE_BUDGET: Duration = Duration::from_secs(3);
/// The most of an answer that is read.
const MAX_BODY: usize = 16 * 1024;

pub fn find(id: &str) -> Option<&'static LinkedApp> {
    LINKED_APPS.iter().find(|a| a.id == id)
}

/// A parsed address: scheme, host (IPv6 without brackets), port, path without a trailing slash.
#[derive(Debug, PartialEq, Eq)]
pub struct Address {
    pub https: bool,
    pub host: String,
    pub port: u16,
    pub path: String,
}

impl Address {
    /// The `Host` header value (brackets kept for IPv6, the port only when it is not the scheme's default).
    fn authority(&self) -> String {
        let host = if self.host.contains(':') { format!("[{}]", self.host) } else { self.host.clone() };
        let default = if self.https { 443 } else { 80 };
        if self.port == default { host } else { format!("{host}:{}", self.port) }
    }

    pub fn url(&self) -> String {
        format!("{}://{}{}", if self.https { "https" } else { "http" }, self.authority(), self.path)
    }
}

/// Accept `http://` or `https://` addresses of the form `scheme://host[:port][/path]` and nothing else: no user name or
/// password (they would be stored in a plain file), no query, no fragment, no whitespace or control character, and only
/// unreserved characters (plus `%` and `/`) in the path. Returns the normalised address (lower-case scheme and host,
/// no trailing slash).
pub fn parse(input: &str) -> Result<Address, &'static str> {
    let s = input.trim();
    if s.is_empty() || s.len() > MAX_URL {
        return Err("Give an address of 1 to 300 characters.");
    }
    let lower = s.to_ascii_lowercase();
    let (https, rest) = if lower.starts_with("https://") {
        (true, &s[8..])
    } else if lower.starts_with("http://") {
        (false, &s[7..])
    } else {
        return Err("The address must start with http:// or https://.");
    };
    if rest.chars().any(|c| c.is_whitespace() || c.is_control()) {
        return Err("The address must not contain spaces.");
    }
    if rest.contains('?') || rest.contains('#') {
        return Err("The address must not contain ? or #.");
    }
    let (authority, path) = match rest.find('/') {
        Some(i) => (&rest[..i], &rest[i..]),
        None => (rest, ""),
    };
    if authority.contains('@') {
        return Err("The address must not contain a user name or password.");
    }
    let (host, port) = if let Some(v6) = authority.strip_prefix('[') {
        let end = v6.find(']').ok_or("Not a valid address.")?;
        let host = &v6[..end];
        if host.is_empty() || !host.chars().all(|c| c.is_ascii_hexdigit() || c == ':' || c == '.') {
            return Err("Not a valid address.");
        }
        (host.to_ascii_lowercase(), &v6[end + 1..])
    } else {
        let (h, p) = match authority.rfind(':') {
            Some(i) => (&authority[..i], &authority[i..]),
            None => (authority, ""),
        };
        let ok = !h.is_empty()
            && h.len() <= 253
            && h.chars().all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '.')
            && !h.starts_with(['-', '.'])
            && !h.ends_with('-');
        if !ok {
            return Err("Not a valid host name.");
        }
        (h.to_ascii_lowercase(), p)
    };
    let port = match port {
        "" => if https { 443 } else { 80 },
        p => match p.strip_prefix(':').and_then(|d| if d.chars().all(|c| c.is_ascii_digit()) { d.parse::<u16>().ok() } else { None }) {
            Some(n) if n > 0 => n,
            _ => return Err("Not a valid port."),
        },
    };
    if !path.chars().all(|c| c.is_ascii_alphanumeric() || "-._~/%".contains(c)) {
        return Err("The path may only contain letters, digits and - . _ ~ / %.");
    }
    let path = path.trim_end_matches('/').to_string();
    Ok(Address { https, host, port, path })
}

/// The user's addresses, by app id. A missing or unreadable file means "all defaults"; unknown ids and addresses that no
/// longer parse are dropped.
pub fn load(dir: &Path) -> BTreeMap<String, String> {
    let Ok(text) = std::fs::read_to_string(dir.join(CONFIG_FILE)) else { return BTreeMap::new() };
    let Ok(v) = serde_json::from_str::<serde_json::Value>(&text) else { return BTreeMap::new() };
    let mut out = BTreeMap::new();
    if let Some(urls) = v.get("urls").and_then(|u| u.as_object()) {
        for (id, url) in urls {
            if let (Some(app), Some(url)) = (find(id), url.as_str()) {
                if let Ok(a) = parse(url) {
                    out.insert(app.id.to_string(), a.url());
                }
            }
        }
    }
    out
}

fn save(dir: &Path, urls: &BTreeMap<String, String>) -> std::io::Result<()> {
    std::fs::create_dir_all(dir)?;
    let text = serde_json::to_string_pretty(&serde_json::json!({ "v": 1, "urls": urls })).map_err(std::io::Error::other)?;
    let tmp = dir.join(format!("{CONFIG_FILE}.tmp"));
    std::fs::write(&tmp, text + "\n")?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&tmp, std::fs::Permissions::from_mode(0o600))?;
    }
    std::fs::rename(&tmp, dir.join(CONFIG_FILE))
}

/// The address in effect for `app`: the user's, or the default.
pub fn effective_url(dir: &Path, app: &LinkedApp) -> String {
    load(dir).remove(app.id).unwrap_or_else(|| app.default_url.to_string())
}

/// What the view lists: id, label, the address in effect and the default.
pub fn list_json(dir: &Path) -> String {
    let saved = load(dir);
    let rows: Vec<serde_json::Value> = LINKED_APPS
        .iter()
        .map(|a| {
            serde_json::json!({
                "id": a.id,
                "label": a.label,
                "url": saved.get(a.id).cloned().unwrap_or_else(|| a.default_url.to_string()),
                "default_url": a.default_url,
            })
        })
        .collect();
    serde_json::Value::Array(rows).to_string()
}

/// Set (or, with an empty address, reset to the default) the address of `id`. Returns the address now in effect.
pub fn set_url(dir: &Path, id: &str, url: &str) -> Result<String, String> {
    let app = find(id).ok_or_else(|| "Not an app of this list.".to_string())?;
    let mut urls = load(dir);
    let effective = if url.trim().is_empty() {
        urls.remove(app.id);
        app.default_url.to_string()
    } else {
        let a = parse(url).map_err(str::to_string)?.url();
        if a == app.default_url { urls.remove(app.id) } else { urls.insert(app.id.to_string(), a.clone()) };
        a
    };
    save(dir, &urls).map_err(|e| format!("Could not save the address ({}).", e.kind()))?;
    Ok(effective)
}

// ---- status -----------------------------------------------------------------------------------------------------

/// The result of one probe, as the view shows it: a fixed state word and a fixed sentence.
#[derive(Debug, PartialEq, Eq, serde::Serialize)]
pub struct Status {
    pub state: &'static str,
    pub text: String,
}

fn status(state: &'static str, text: impl Into<String>) -> Status {
    Status { state, text: text.into() }
}

/// Classify an answer of `GET <address>/health`. Only the status code and three well-known JSON fields are read
/// (`connected`, `ok`, `status`); nothing of the answer is shown verbatim.
pub fn classify(code: u16, body: &[u8]) -> Status {
    match code {
        200..=299 => {
            let v: serde_json::Value = serde_json::from_slice(body).unwrap_or(serde_json::Value::Null);
            let reports_problem = v.get("ok").and_then(|x| x.as_bool()) == Some(false)
                || v.get("status").and_then(|x| x.as_str()).is_some_and(|s| !["ok", "healthy", "up", "pass", "ready"].contains(&s.to_ascii_lowercase().as_str()));
            if v.get("connected").and_then(|x| x.as_bool()) == Some(false) {
                status("partial", "Running; the system it works through is not connected yet.")
            } else if reports_problem {
                status("partial", "Running, but it reports a problem.")
            } else {
                status("up", "Running.")
            }
        }
        401 | 403 => status("signin", format!("Answers, and asks for a sign-in (HTTP {code}). Open it to sign in.")),
        300..=399 => status("other", format!("Answers with a redirect (HTTP {code}). Open it to see where it leads.")),
        _ => status("error", format!("Answers with an error (HTTP {code}).")),
    }
}

fn unreachable(kind: std::io::ErrorKind) -> Status {
    let why = match kind {
        std::io::ErrorKind::ConnectionRefused => "nothing is listening there",
        std::io::ErrorKind::TimedOut | std::io::ErrorKind::WouldBlock => "no answer in time",
        std::io::ErrorKind::NotFound => "the host name is not known",
        _ => "the connection failed",
    };
    status("down", format!("Not reachable: {why}."))
}

/// Remove HTTP/1.1 chunked framing (best effort; a malformed body gives what was decoded so far).
fn dechunk(mut b: &[u8]) -> Vec<u8> {
    let mut out = Vec::new();
    while let Some(eol) = b.windows(2).position(|w| w == b"\r\n") {
        let size = std::str::from_utf8(&b[..eol]).ok().and_then(|l| usize::from_str_radix(l.split(';').next().unwrap_or("").trim(), 16).ok());
        let Some(size) = size else { break };
        b = &b[eol + 2..];
        if size == 0 || b.len() < size {
            out.extend_from_slice(&b[..size.min(b.len())]);
            break;
        }
        out.extend_from_slice(&b[..size]);
        b = b.get(size + 2..).unwrap_or(&[]);
    }
    out
}

/// One plain-http `GET`, `Connection: close`, no redirect followed, at most MAX_BODY bytes, bounded by `budget`.
pub fn http_get(addr: &Address, path: &str, budget: Duration) -> Result<(u16, Vec<u8>), std::io::ErrorKind> {
    let deadline = Instant::now() + budget;
    let left = || deadline.saturating_duration_since(Instant::now()).max(Duration::from_millis(1));
    let targets: Vec<_> = (addr.host.as_str(), addr.port).to_socket_addrs().map_err(|_| std::io::ErrorKind::NotFound)?.collect();
    let mut last = std::io::ErrorKind::NotFound;
    let mut stream = None;
    for t in targets {
        if Instant::now() >= deadline {
            return Err(std::io::ErrorKind::TimedOut);
        }
        match TcpStream::connect_timeout(&t, left()) {
            Ok(s) => {
                stream = Some(s);
                break;
            }
            Err(e) => last = e.kind(),
        }
    }
    let mut s = stream.ok_or(last)?;
    s.set_write_timeout(Some(left())).ok();
    let req = format!(
        "GET {path} HTTP/1.1\r\nHost: {}\r\nAccept: application/json\r\nUser-Agent: agentic-apps-launcher\r\nConnection: close\r\n\r\n",
        addr.authority()
    );
    s.write_all(req.as_bytes()).map_err(|e| e.kind())?;
    let mut buf = Vec::new();
    let mut chunk = [0u8; 2048];
    loop {
        if Instant::now() >= deadline {
            return Err(std::io::ErrorKind::TimedOut);
        }
        s.set_read_timeout(Some(left())).ok();
        match s.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => {
                buf.extend_from_slice(&chunk[..n]);
                if buf.len() > MAX_BODY {
                    break;
                }
            }
            Err(e) if buf.is_empty() => return Err(e.kind()),
            Err(_) => break,
        }
    }
    let head_end = buf.windows(4).position(|w| w == b"\r\n\r\n").ok_or(std::io::ErrorKind::InvalidData)?;
    let head = String::from_utf8_lossy(&buf[..head_end]).to_string();
    let code = head
        .lines()
        .next()
        .filter(|l| l.starts_with("HTTP/1."))
        .and_then(|l| l.split_whitespace().nth(1))
        .and_then(|c| c.parse::<u16>().ok())
        .ok_or(std::io::ErrorKind::InvalidData)?;
    let body = &buf[head_end + 4..];
    let chunked = head.lines().any(|l| {
        let l = l.to_ascii_lowercase();
        l.starts_with("transfer-encoding:") && l.contains("chunked")
    });
    Ok((code, if chunked { dechunk(body) } else { body.to_vec() }))
}

/// Probe `<address>/health`. Plain http goes over a socket of this process; https goes through the system's URL loading
/// (NSURLSession, ephemeral: no cookie, no cache) in the mas flavour on macOS. Without it an https address is not checked.
pub fn probe(url: &str, budget: Duration) -> Status {
    let addr = match parse(url) {
        Ok(a) => a,
        Err(_) => return status("error", "The address is not valid."),
    };
    let path = format!("{}/health", addr.path);
    if !addr.https {
        return match http_get(&addr, &path, budget) {
            Ok((code, body)) => classify(code, &body),
            Err(std::io::ErrorKind::InvalidData) => status("error", "Something answers there, but not over HTTP."),
            Err(kind) => unreachable(kind),
        };
    }
    #[cfg(all(feature = "mas", target_os = "macos"))]
    {
        match macos::https_get(&format!("{}/health", addr.url()), budget) {
            Ok((code, body)) => classify(code, &body),
            Err(text) => status("down", text),
        }
    }
    #[cfg(not(all(feature = "mas", target_os = "macos")))]
    {
        status("unchecked", "Not checked: https is probed by the Mac App Store build only.")
    }
}

/// Probe every app of the list at once (each bounded by PROBE_BUDGET). JSON: `{ "<id>": {"state", "text"}, ... }`.
pub fn status_json(dir: &Path) -> String {
    let urls: Vec<(&'static str, String)> = LINKED_APPS.iter().map(|a| (a.id, effective_url(dir, a))).collect();
    let results: Vec<(&'static str, Status)> = std::thread::scope(|sc| {
        let handles: Vec<_> = urls.iter().map(|(id, url)| (*id, sc.spawn(move || probe(url, PROBE_BUDGET)))).collect();
        handles
            .into_iter()
            .map(|(id, h)| (id, h.join().unwrap_or_else(|_| status("error", "The check failed."))))
            .collect()
    });
    let map: serde_json::Map<String, serde_json::Value> =
        results.into_iter().map(|(id, s)| (id.to_string(), serde_json::to_value(s).unwrap_or_default())).collect();
    serde_json::Value::Object(map).to_string()
}

#[cfg(all(feature = "mas", target_os = "macos"))]
mod macos {
    use block2::RcBlock;
    use objc2_foundation::{
        NSData, NSError, NSHTTPURLResponse, NSString, NSURLRequest, NSURLRequestCachePolicy, NSURLResponse, NSURLSession,
        NSURLSessionConfiguration, NSURL,
    };
    use std::time::Duration;

    /// One `GET` through an ephemeral NSURLSession (system TLS and proxy settings, App Transport Security applies: a
    /// valid certificate is required). Returns the status code and at most MAX_BODY bytes of the body.
    pub fn https_get(url: &str, budget: Duration) -> Result<(u16, Vec<u8>), String> {
        let u = NSURL::URLWithString(&NSString::from_str(url)).ok_or_else(|| "The address is not valid.".to_string())?;
        let secs = budget.as_secs_f64();
        let req = NSURLRequest::requestWithURL_cachePolicy_timeoutInterval(&u, NSURLRequestCachePolicy::ReloadIgnoringLocalCacheData, secs);
        let cfg = NSURLSessionConfiguration::ephemeralSessionConfiguration();
        cfg.setTimeoutIntervalForResource(secs);
        let session = NSURLSession::sessionWithConfiguration(&cfg);
        let (tx, rx) = std::sync::mpsc::channel::<Result<(u16, Vec<u8>), String>>();
        let done = RcBlock::new(move |data: *mut NSData, resp: *mut NSURLResponse, err: *mut NSError| {
            // SAFETY: NSURLSession passes valid (or nil) object pointers that live for the duration of the call.
            let out = if !err.is_null() || resp.is_null() {
                Err("Not reachable: the secure connection failed or there was no answer in time.".to_string())
            } else {
                let resp = unsafe { &*resp };
                match resp.downcast_ref::<NSHTTPURLResponse>() {
                    Some(h) => {
                        let mut body = if data.is_null() { Vec::new() } else { unsafe { &*data }.to_vec() };
                        body.truncate(super::MAX_BODY);
                        Ok((u16::try_from(h.statusCode()).unwrap_or(0), body))
                    }
                    None => Err("Something answers there, but not over HTTP.".to_string()),
                }
            };
            let _ = tx.send(out);
        });
        // SAFETY: the block is 'static, only sends on a channel, and is retained by the task until it has run.
        let task = unsafe { session.dataTaskWithRequest_completionHandler(&req, &done) };
        task.resume();
        let out = rx
            .recv_timeout(budget + Duration::from_secs(1))
            .unwrap_or_else(|_| Err("Not reachable: no answer in time.".to_string()));
        session.invalidateAndCancel();
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;

    fn tmp_dir(tag: &str) -> std::path::PathBuf {
        let mut r = [0u8; 6];
        getrandom::fill(&mut r).unwrap();
        let n: String = r.iter().map(|b| format!("{b:02x}")).collect();
        std::env::temp_dir().join(format!("rdo-linked-test-{tag}-{n}"))
    }

    #[test]
    fn the_list_is_the_console_and_the_six_domain_agents_on_their_documented_ports() {
        let ids: Vec<&str> = LINKED_APPS.iter().map(|a| a.id).collect();
        assert_eq!(ids, ["console", "revenue", "intelligence", "content", "finance", "customer-success", "security-compliance"]);
        let ports: Vec<u16> = LINKED_APPS.iter().map(|a| parse(a.default_url).unwrap().port).collect();
        assert_eq!(ports, [8080, 8220, 8221, 8222, 8231, 8232, 8230]);
        for a in LINKED_APPS {
            assert_eq!(parse(a.default_url).unwrap().url(), a.default_url, "defaults are already normalised");
        }
    }

    #[test]
    fn addresses_are_normalised_and_anything_else_is_refused() {
        let a = parse("  HTTPS://Apps.Example.Invalid/Revenue/ ").unwrap();
        assert_eq!(a, Address { https: true, host: "apps.example.invalid".into(), port: 443, path: "/Revenue".into() });
        assert_eq!(a.url(), "https://apps.example.invalid/Revenue");
        assert_eq!(parse("http://192.0.2.10:8220").unwrap().url(), "http://192.0.2.10:8220");
        assert_eq!(parse("http://192.0.2.10:80/").unwrap().url(), "http://192.0.2.10");
        assert_eq!(parse("http://[2001:db8::1]:8221").unwrap().url(), "http://[2001:db8::1]:8221");
        for bad in [
            "",
            "ftp://192.0.2.1",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "192.0.2.1:8220",
            "http://user:pass@192.0.2.1",
            "http://192.0.2.1/?q=1",
            "http://192.0.2.1/#lc=abc",
            "http://192.0.2.1:0",
            "http://192.0.2.1:99999",
            "http://192.0.2.1:80a",
            "http://192.0.2.1/a b",
            "http://192.0.2.1/<script>",
            "http://192.0.2.1/\"",
            "http://exa_mple.invalid",
            "http://-example.invalid",
            "http://",
            "http://[zz::1]",
        ] {
            assert!(parse(bad).is_err(), "{bad:?}");
        }
        assert!(parse(&format!("http://example.invalid/{}", "a".repeat(300))).is_err(), "too long");
    }

    #[test]
    fn addresses_are_saved_privately_reset_by_an_empty_value_and_bad_entries_are_ignored() {
        let dir = tmp_dir("cfg");
        assert!(load(&dir).is_empty(), "no file: all defaults");
        assert_eq!(set_url(&dir, "revenue", "https://apps.example.invalid/revenue/").unwrap(), "https://apps.example.invalid/revenue");
        assert_eq!(effective_url(&dir, find("revenue").unwrap()), "https://apps.example.invalid/revenue");
        assert_eq!(effective_url(&dir, find("finance").unwrap()), "http://127.0.0.1:8231");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(std::fs::metadata(dir.join(CONFIG_FILE)).unwrap().permissions().mode() & 0o777, 0o600);
        }
        assert!(set_url(&dir, "revenue", "http://user:pw@192.0.2.1").is_err());
        assert!(set_url(&dir, "not-an-app", "http://192.0.2.1").is_err());
        let rows: serde_json::Value = serde_json::from_str(&list_json(&dir)).unwrap();
        assert_eq!(rows[1]["url"], "https://apps.example.invalid/revenue");
        assert_eq!(rows[1]["default_url"], "http://127.0.0.1:8220");
        assert_eq!(set_url(&dir, "revenue", "  ").unwrap(), "http://127.0.0.1:8220", "empty resets");
        assert!(load(&dir).is_empty());

        // a hand-edited file with an unknown id and an address that does not parse: both dropped
        std::fs::write(dir.join(CONFIG_FILE), r#"{"v":1,"urls":{"evil":"http://192.0.2.1","content":"javascript:x","finance":"http://192.0.2.7:9"}}"#).unwrap();
        let m = load(&dir);
        assert_eq!(m.len(), 1);
        assert_eq!(m["finance"], "http://192.0.2.7:9");
        std::fs::write(dir.join(CONFIG_FILE), "not json").unwrap();
        assert!(load(&dir).is_empty());
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn answers_are_classified_by_code_and_three_known_fields_and_never_echoed() {
        assert_eq!(classify(200, br#"{"ok":true,"suite":"revenue"}"#).state, "up");
        assert_eq!(classify(200, br#"{"status":"ok","connected":true}"#).state, "up");
        assert_eq!(classify(200, b"not json").state, "up");
        assert_eq!(classify(200, br#"{"status":"ok","connected":false}"#).state, "partial");
        assert_eq!(classify(200, br#"{"ok":false}"#).state, "partial");
        let s = classify(200, br#"{"status":"<b>owned</b>"}"#);
        assert_eq!(s.state, "partial");
        assert!(!s.text.contains("owned"), "nothing of the answer is shown");
        assert_eq!(classify(401, b"").state, "signin");
        assert_eq!(classify(403, b"").state, "signin");
        assert_eq!(classify(302, b"").state, "other");
        assert_eq!(classify(503, br#"{"status":"unhealthy"}"#).state, "error");
    }

    /// A one-shot HTTP server on 127.0.0.1 that records the request and answers `reply`.
    fn serve_once(reply: &'static str) -> (u16, std::thread::JoinHandle<String>) {
        let l = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = l.local_addr().unwrap().port();
        let h = std::thread::spawn(move || {
            let (mut c, _) = l.accept().unwrap();
            let mut req = Vec::new();
            let mut b = [0u8; 1024];
            while !req.windows(4).any(|w| w == b"\r\n\r\n") {
                let n = c.read(&mut b).unwrap();
                if n == 0 { break; }
                req.extend_from_slice(&b[..n]);
            }
            c.write_all(reply.as_bytes()).unwrap();
            String::from_utf8_lossy(&req).to_string()
        });
        (port, h)
    }

    #[test]
    fn the_probe_gets_health_under_the_base_path_without_any_credential() {
        let (port, h) = serve_once("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 39\r\n\r\n{\"status\":\"ok\",\"connected\":false,\"x\":1}");
        let s = probe(&format!("http://127.0.0.1:{port}/sub/"), Duration::from_secs(3));
        let req = h.join().unwrap();
        assert!(req.starts_with("GET /sub/health HTTP/1.1\r\n"), "{req}");
        assert!(req.contains(&format!("\r\nHost: 127.0.0.1:{port}\r\n")), "{req}");
        let lower = req.to_ascii_lowercase();
        assert!(!lower.contains("authorization") && !lower.contains("cookie") && !lower.contains("x-agentic"), "{req}");
        assert_eq!(s.state, "partial", "{s:?}");
    }

    #[test]
    fn a_chunked_answer_is_decoded_and_a_non_http_peer_is_named() {
        let (port, h) = serve_once("HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nb\r\n{\"ok\":false\r\n1\r\n}\r\n0\r\n\r\n");
        assert_eq!(probe(&format!("http://127.0.0.1:{port}"), Duration::from_secs(3)).state, "partial");
        h.join().unwrap();
        let (port, h) = serve_once("SSH-2.0-OpenSSH_9.9\r\n\r\n");
        let s = probe(&format!("http://127.0.0.1:{port}"), Duration::from_secs(3));
        h.join().unwrap();
        assert_eq!((s.state, s.text.as_str()), ("error", "Something answers there, but not over HTTP."));
    }

    #[test]
    fn nothing_listening_and_a_silent_peer_are_reported_as_not_reachable_within_the_budget() {
        let free = TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap().port(); // bound then dropped: refused
        let s = probe(&format!("http://127.0.0.1:{free}"), Duration::from_secs(3));
        assert_eq!(s.state, "down", "{s:?}");
        // Windows retries a refused loopback connect for about 2 s before it reports it; the budget may end first there
        assert!(s.text.contains("nothing is listening") || (cfg!(windows) && s.text.contains("no answer in time")), "{s:?}");

        let silent = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = silent.local_addr().unwrap().port();
        let t0 = Instant::now();
        let s = probe(&format!("http://127.0.0.1:{port}"), Duration::from_millis(400));
        assert!(t0.elapsed() < Duration::from_secs(2), "bounded by the budget");
        assert_eq!(s.state, "down", "{s:?}");
        drop(silent);
    }

    /// The https path (NSURLSession, mas flavour) against a local peer that does not speak TLS: a bounded "not reachable",
    /// and the completion handler's answer arrives through the channel (no hang, no crash).
    #[cfg(all(feature = "mas", target_os = "macos"))]
    #[test]
    fn an_https_address_goes_through_the_system_url_loading_and_a_failed_tls_handshake_is_not_reachable() {
        let l = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = l.local_addr().unwrap().port();
        let h = std::thread::spawn(move || {
            let (mut c, _) = l.accept().unwrap();
            let mut b = [0u8; 512];
            let n = c.read(&mut b).unwrap_or(0);
            let _ = c.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}");
            b[..n].to_vec()
        });
        let t0 = Instant::now();
        let s = probe(&format!("https://127.0.0.1:{port}"), Duration::from_secs(3));
        assert!(t0.elapsed() < Duration::from_secs(5), "bounded");
        assert_eq!(s.state, "down", "{s:?}");
        let first = h.join().unwrap();
        assert_eq!(first.first(), Some(&0x16), "the peer received a TLS ClientHello, not plain HTTP");
    }

    #[test]
    fn status_json_has_one_entry_per_app() {
        let dir = tmp_dir("status");
        // point every app at a closed local port so that nothing outside this test is contacted
        let free = TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap().port();
        for a in LINKED_APPS {
            set_url(&dir, a.id, &format!("http://127.0.0.1:{free}/{}", a.id)).unwrap();
        }
        let v: serde_json::Value = serde_json::from_str(&status_json(&dir)).unwrap();
        for a in LINKED_APPS {
            assert_eq!(v[a.id]["state"], "down", "{}", a.id);
        }
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
