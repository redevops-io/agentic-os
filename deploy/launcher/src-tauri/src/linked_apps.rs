// The connected-client part of the Apps view, in every build.
//
// The sandboxed Store build cannot run Docker, so it never starts or stops the business apps; the default build starts
// them with Docker when Docker is there, and connects to them wherever they run otherwise. Both show the apps
// wherever they already run (started from the DMG build or Docker on this Mac, or a hosted deployment): one row per
// app, with an address the user can change, a status read from the app's own `GET <address>/health` and a button that
// opens the address in the browser.
//
// `/health` is the existing liveness endpoint of every agent (apps/_route_table.py: PUBLIC, "liveness only: {status,
// a connectivity boolean per backend}, no business data"; app_kit/suite_server.py; deploy/apps/README.md "Verify"), and
// the console answers it too. Nothing new is added to any app. The probe sends no credential and no cookie, follows no
// redirect (plain http or https), answers no authentication challenge other than the server's certificate, reads at
// most MAX_BODY bytes, and shows only a fixed sentence (never text from the answer). Host name resolution is inside the
// per-app budget.
//
// Plain http is accepted only for this Mac and for private network addresses (`plain_http_allowed`); anything else must
// use https. A row that still has its default (loopback) address is not confirmed to be the app: any local process can
// listen on that port. Its answer is shown as "not confirmed" until the user saves an address for the row (Save, also on
// the default), and never as a plain "Running." (security review of #1146, L-2).
//
// The default addresses are the ports deploy/apps/compose.yml and its README use (console 8080, agents 8220-8232). The
// compose file publishes only the console's port on the host; an agent row answers once its port is published or the
// row points at where the agent is reachable (README "Verify" loop).
//
// Compiled in both flavours. The https probe uses NSURLSession on macOS (both flavours); elsewhere an https address is shown
// as not checked.

use std::collections::BTreeMap;
use std::io::{Read, Write};
use std::net::{IpAddr, Ipv4Addr, SocketAddr, TcpStream, ToSocketAddrs};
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

/// Whether plain `http://` is accepted for `host` (a normalised host of `parse`): this Mac (`localhost`, 127.0.0.0/8,
/// ::1), a private network address (10/8, 172.16/12, 192.168/16, link-local 169.254/16 and fe80::/10, unique local
/// fc00::/7, and IPv4-mapped forms of these) or a `.local` (Bonjour) name. Anything else must use https, so that Open
/// never sends the user, or what they type, over cleartext across a network that is not theirs.
pub fn plain_http_allowed(host: &str) -> bool {
    fn v4(ip: Ipv4Addr) -> bool {
        ip.is_loopback() || ip.is_private() || ip.is_link_local()
    }
    match host.parse::<IpAddr>() {
        Ok(IpAddr::V4(ip)) => v4(ip),
        Ok(IpAddr::V6(ip)) => {
            let first = ip.segments()[0];
            ip.is_loopback() || first & 0xffc0 == 0xfe80 || first & 0xfe00 == 0xfc00 || ip.to_ipv4_mapped().is_some_and(v4)
        }
        Err(_) => {
            let h = host.strip_suffix('.').unwrap_or(host);
            h == "localhost" || (h.len() > ".local".len() && h.ends_with(".local"))
        }
    }
}

/// Accept `http://` or `https://` addresses of the form `scheme://host[:port][/path]` and nothing else: no user name or
/// password (they would be stored in a plain file), no query, no fragment, no whitespace or control character, and only
/// unreserved characters (plus `%` and `/`) in the path. Plain `http://` only for the hosts of `plain_http_allowed`.
/// Returns the normalised address (lower-case scheme and host, no trailing slash).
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
    if !https && !plain_http_allowed(&host) {
        return Err("Plain http:// is accepted only for this Mac (localhost, 127.x.x.x), a private network address (10.x, \
                    172.16-31.x, 192.168.x, 169.254.x, fc00::/7, fe80::/10) or a .local name. Use https:// for this address.");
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

/// Create `path`, which must not exist yet (O_CREAT|O_EXCL: a file or a symlink already there is refused, never
/// followed), mode 0600 from the start on Unix; write `bytes` and flush them to disk. On a failure after the create, the
/// new file is removed.
fn write_new_private(path: &Path, bytes: &[u8]) -> std::io::Result<()> {
    let mut opts = std::fs::OpenOptions::new();
    opts.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600).custom_flags(libc::O_NOFOLLOW);
    }
    let mut f = opts.open(path)?;
    let written = f.write_all(bytes).and_then(|()| f.sync_all());
    if written.is_err() {
        drop(f);
        let _ = std::fs::remove_file(path);
    }
    written
}

/// Write the addresses: a new private file under a random name in the same directory (`write_new_private`), then an
/// atomic rename over CONFIG_FILE.
fn save(dir: &Path, urls: &BTreeMap<String, String>) -> std::io::Result<()> {
    std::fs::create_dir_all(dir)?;
    let text = serde_json::to_string_pretty(&serde_json::json!({ "v": 1, "urls": urls })).map_err(std::io::Error::other)?;
    let mut r = [0u8; 12];
    getrandom::fill(&mut r).map_err(|_| std::io::Error::other("no system randomness"))?;
    let unique: String = r.iter().map(|b| format!("{b:02x}")).collect();
    let tmp = dir.join(format!(".{CONFIG_FILE}.{unique}.tmp"));
    write_new_private(&tmp, (text + "\n").as_bytes())?;
    let renamed = std::fs::rename(&tmp, dir.join(CONFIG_FILE));
    if renamed.is_err() {
        let _ = std::fs::remove_file(&tmp);
    }
    renamed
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

/// Set (or, with an empty address, reset to the default) the address of `id`. Returns the address now in effect. A saved
/// address, the default included, is one the user has confirmed for the row (see `row_status`); an empty one removes it.
pub fn set_url(dir: &Path, id: &str, url: &str) -> Result<String, String> {
    let app = find(id).ok_or_else(|| "Not an app of this list.".to_string())?;
    let mut urls = load(dir);
    let effective = if url.trim().is_empty() {
        urls.remove(app.id);
        app.default_url.to_string()
    } else {
        let a = parse(url).map_err(str::to_string)?.url();
        urls.insert(app.id.to_string(), a.clone());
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
        300..=399 => status("other", format!("Redirects elsewhere (HTTP {code}); the check does not follow it. Open it to see where it leads.")),
        _ => status("error", format!("Answers with an error (HTTP {code}).")),
    }
}

/// The status of a row whose address is still the default, which the user has not confirmed: any local process can listen
/// on a default loopback port, so an answer there is not shown as this app running, and a sign-in there is not
/// encouraged (security review of #1146, L-2). Errors and "not reachable" are shown as they are.
pub fn unconfirmed_default(s: Status) -> Status {
    const CONFIRM: &str = "Press Save to confirm the address.";
    match s.state {
        "up" | "partial" => status("partial", format!("Something answers at the default address, but it is not confirmed to be this app. {CONFIRM}")),
        "signin" => status("signin", format!("Something at the default address asks for a sign-in, but it is not confirmed to be this app. {CONFIRM}")),
        "other" => status("other", format!("Something at the default address redirects elsewhere; it is not confirmed to be this app. {CONFIRM}")),
        _ => s,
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

/// The socket addresses of `host:port` within `budget`. An IP literal needs no lookup. A name is resolved by `lookup` on a
/// helper thread (`getaddrinfo` blocks for the resolver's own timeout, often 5-30 s on a dead or captive network); when it
/// is late the probe gives up (TimedOut) and the helper is left to end on its own when the resolver gives up. One helper
/// per name-addressed row is started per check.
fn resolve_within<F>(host: &str, port: u16, budget: Duration, lookup: F) -> Result<Vec<SocketAddr>, std::io::ErrorKind>
where
    F: FnOnce(String, u16) -> std::io::Result<Vec<SocketAddr>> + Send + 'static,
{
    if let Ok(ip) = host.parse::<IpAddr>() {
        return Ok(vec![SocketAddr::new(ip, port)]);
    }
    let (tx, rx) = std::sync::mpsc::channel();
    let name = host.to_string();
    std::thread::Builder::new()
        .name("linked-apps-dns".into())
        .spawn(move || {
            let _ = tx.send(lookup(name, port));
        })
        .map_err(|e| e.kind())?;
    match rx.recv_timeout(budget) {
        Ok(Ok(v)) if !v.is_empty() => Ok(v),
        Ok(_) => Err(std::io::ErrorKind::NotFound),
        Err(_) => Err(std::io::ErrorKind::TimedOut),
    }
}

fn system_lookup(host: String, port: u16) -> std::io::Result<Vec<SocketAddr>> {
    (host.as_str(), port).to_socket_addrs().map(|a| a.collect())
}

/// One plain-http `GET`, `Connection: close`, no redirect followed, at most MAX_BODY bytes, bounded by `budget` (name
/// resolution included).
pub fn http_get(addr: &Address, path: &str, budget: Duration) -> Result<(u16, Vec<u8>), std::io::ErrorKind> {
    let deadline = Instant::now() + budget;
    let left = || deadline.saturating_duration_since(Instant::now()).max(Duration::from_millis(1));
    let targets = resolve_within(&addr.host, addr.port, left(), system_lookup)?;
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
/// (NSURLSession, ephemeral: no cookie, no cache) on macOS, in both flavours. Without it an https address is not checked.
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
    #[cfg(target_os = "macos")]
    {
        match macos::https_get(&format!("{}/health", addr.url()), budget) {
            Ok((code, body)) => classify(code, &body),
            Err(s) => s,
        }
    }
    #[cfg(not(target_os = "macos"))]
    {
        status("unchecked", "Not checked: https is probed on macOS only.")
    }
}

/// The status of one row: the probe of `url`, shown as not confirmed (`unconfirmed_default`) unless the user saved the
/// row's address.
pub fn row_status(url: &str, confirmed: bool, budget: Duration) -> Status {
    let s = probe(url, budget);
    if confirmed { s } else { unconfirmed_default(s) }
}

/// Probe every app of the list at once (each bounded by PROBE_BUDGET). JSON: `{ "<id>": {"state", "text"}, ... }`.
pub fn status_json(dir: &Path) -> String {
    let saved = load(dir);
    let rows: Vec<(&'static str, String, bool)> = LINKED_APPS
        .iter()
        .map(|a| match saved.get(a.id) {
            Some(url) => (a.id, url.clone(), true),
            None => (a.id, a.default_url.to_string(), false),
        })
        .collect();
    let results: Vec<(&'static str, Status)> = std::thread::scope(|sc| {
        let handles: Vec<_> =
            rows.iter().map(|(id, url, confirmed)| (*id, sc.spawn(move || row_status(url, *confirmed, PROBE_BUDGET)))).collect();
        handles
            .into_iter()
            .map(|(id, h)| (id, h.join().unwrap_or_else(|_| status("error", "The check failed."))))
            .collect()
    });
    let map: serde_json::Map<String, serde_json::Value> =
        results.into_iter().map(|(id, s)| (id.to_string(), serde_json::to_value(s).unwrap_or_default())).collect();
    serde_json::Value::Object(map).to_string()
}

/// The most addresses one `urls_status_json` call probes (the linked suite services the sidecar's configuration reports).
pub const MAX_PROBED_URLS: usize = 24;

/// Probe the addresses the page passes: the linked suite services of the per-installation configuration (named by the person
/// or by the suite's own manifest, so each is shown as confirmed). Each address is parsed again here; an invalid one is
/// reported as such and never contacted. JSON: `[{"url", "state", "text"}, ...]` in the given order.
pub fn urls_status_json(urls: &[String]) -> Result<String, String> {
    if urls.len() > MAX_PROBED_URLS {
        return Err("Too many addresses to check at once.".to_string());
    }
    let results: Vec<Status> = std::thread::scope(|sc| {
        let handles: Vec<_> = urls
            .iter()
            .map(|u| {
                sc.spawn(move || match parse(u) {
                    Ok(a) => row_status(&a.url(), true, PROBE_BUDGET),
                    Err(_) => status("error", "The address is not valid."),
                })
            })
            .collect();
        handles.into_iter().map(|h| h.join().unwrap_or_else(|_| status("error", "The check failed."))).collect()
    });
    let rows: Vec<serde_json::Value> = urls
        .iter()
        .zip(results)
        .map(|(u, s)| {
            let mut v = serde_json::to_value(s).unwrap_or_default();
            if let Some(o) = v.as_object_mut() {
                o.insert("url".to_string(), serde_json::Value::String(u.clone()));
            }
            v
        })
        .collect();
    Ok(serde_json::Value::Array(rows).to_string())
}

/// What an https probe ends with: the status code and at most MAX_BODY bytes of the body, or a status to show as it is.
pub type ProbeOutcome = Result<(u16, Vec<u8>), Status>;

/// The kind of an authentication challenge the system passes to the https probe.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Challenge {
    /// The server's certificate: left to the system's default handling (trust store, App Transport Security).
    ServerTrust,
    /// A TLS client certificate: refused.
    ClientCertificate,
    /// Any HTTP authentication (Basic, Digest, NTLM, Negotiate/Kerberos, ...): refused, so that no credential of the Mac or
    /// of the user is ever offered.
    Other,
}

/// The decisions of the https probe's session delegate (`macos::ProbeDelegate`), kept free of Objective-C so that they
/// are unit tested in both flavours. The first decisive event fixes the outcome; later events change nothing.
#[derive(Debug, Default)]
pub struct HttpsProbe {
    code: Option<u16>,
    body: Vec<u8>,
    done: bool,
    outcome: Option<ProbeOutcome>,
}

impl HttpsProbe {
    fn finish(&mut self, out: ProbeOutcome) {
        if !self.done {
            self.done = true;
            self.outcome = Some(out);
        }
    }

    /// The outcome, once, when the probe has one.
    pub fn take_outcome(&mut self) -> Option<ProbeOutcome> {
        self.outcome.take()
    }

    /// A redirect is never followed (the delegate answers it with no request): the probe ends with the redirect's code,
    /// which `classify` shows as "redirects elsewhere", the same as on plain http.
    pub fn on_redirect(&mut self, code: u16) {
        self.finish(Ok((code, Vec::new())));
    }

    /// Returns true for "default handling" (the server's certificate only) and false for "cancel the challenge".
    pub fn on_challenge(&mut self, kind: Challenge) -> bool {
        match kind {
            Challenge::ServerTrust => true,
            Challenge::ClientCertificate => {
                self.finish(Err(status("signin", "Asks for a client certificate, which the check does not send. Open it to sign in.")));
                false
            }
            Challenge::Other => {
                self.finish(Err(status("signin", "Answers, and asks for a sign-in. Open it to sign in.")));
                false
            }
        }
    }

    /// `http_code` is None when the answer is not an HTTP response. Returns true to receive the body.
    pub fn on_response(&mut self, http_code: Option<u16>) -> bool {
        match http_code {
            Some(c) if !self.done => {
                self.code = Some(c);
                true
            }
            Some(_) => false,
            None => {
                self.finish(Err(status("error", "Something answers there, but not over HTTP.")));
                false
            }
        }
    }

    /// Keeps at most MAX_BODY bytes. Returns false (cancel the task) once the cap is reached or the outcome is fixed.
    pub fn on_data(&mut self, data: &[u8]) -> bool {
        if self.done {
            return false;
        }
        let room = MAX_BODY.saturating_sub(self.body.len());
        self.body.extend_from_slice(&data[..data.len().min(room)]);
        if self.body.len() >= MAX_BODY {
            let body = std::mem::take(&mut self.body);
            self.finish(Ok((self.code.unwrap_or(0), body)));
            return false;
        }
        true
    }

    /// The task ended (`failed`: with an error, a cancellation included).
    pub fn on_complete(&mut self, failed: bool) {
        match self.code {
            Some(c) if !failed => {
                let body = std::mem::take(&mut self.body);
                self.finish(Ok((c, body)));
            }
            _ => self.finish(Err(status("down", "Not reachable: the secure connection failed or there was no answer in time."))),
        }
    }
}

#[cfg(target_os = "macos")]
mod macos {
    use super::{status, Challenge, HttpsProbe, ProbeOutcome};
    use block2::DynBlock;
    use objc2::rc::Retained;
    use objc2::runtime::ProtocolObject;
    use objc2::{define_class, msg_send, AnyThread, DefinedClass};
    use objc2_foundation::{
        NSData, NSError, NSHTTPURLResponse, NSObject, NSObjectProtocol, NSString, NSURLAuthenticationChallenge,
        NSURLAuthenticationMethodClientCertificate, NSURLAuthenticationMethodServerTrust, NSURLCredential, NSURLRequest,
        NSURLRequestCachePolicy, NSURLResponse, NSURLSession, NSURLSessionAuthChallengeDisposition, NSURLSessionConfiguration,
        NSURLSessionDataDelegate, NSURLSessionDataTask, NSURLSessionDelegate, NSURLSessionResponseDisposition, NSURLSessionTask,
        NSURLSessionTaskDelegate, NSURL,
    };
    use std::sync::mpsc::Sender;
    use std::sync::Mutex;
    use std::time::Duration;

    type ChallengeHandler = DynBlock<dyn Fn(NSURLSessionAuthChallengeDisposition, *mut NSURLCredential)>;

    pub struct Ivars {
        probe: Mutex<HttpsProbe>,
        tx: Mutex<Option<Sender<ProbeOutcome>>>,
    }

    fn code(n: isize) -> u16 {
        u16::try_from(n).unwrap_or(0)
    }

    define_class!(
        // The session's delegate. It runs on the session's own serial delegate queue. Each method locks a mutex, calls
        // HttpsProbe and calls the system's completion handler exactly once; none can panic (a poisoned mutex is recovered).
        #[unsafe(super = NSObject)]
        #[name = "RDOLinkedAppsProbeDelegate"]
        #[ivars = Ivars]
        struct ProbeDelegate;

        unsafe impl NSObjectProtocol for ProbeDelegate {}

        unsafe impl NSURLSessionDelegate for ProbeDelegate {
            #[unsafe(method(URLSession:didReceiveChallenge:completionHandler:))]
            fn session_challenge(&self, _session: &NSURLSession, challenge: &NSURLAuthenticationChallenge, handler: &ChallengeHandler) {
                self.challenge(challenge, handler);
            }
        }

        unsafe impl NSURLSessionTaskDelegate for ProbeDelegate {
            #[unsafe(method(URLSession:task:willPerformHTTPRedirection:newRequest:completionHandler:))]
            fn redirect(
                &self,
                _session: &NSURLSession,
                _task: &NSURLSessionTask,
                response: &NSHTTPURLResponse,
                _request: &NSURLRequest,
                handler: &DynBlock<dyn Fn(*mut NSURLRequest)>,
            ) {
                self.update(|p| p.on_redirect(code(response.statusCode())));
                // nil: the redirect is not followed; the task completes with the redirect response itself
                handler.call((std::ptr::null_mut(),));
            }

            #[unsafe(method(URLSession:task:didReceiveChallenge:completionHandler:))]
            fn task_challenge(
                &self,
                _session: &NSURLSession,
                _task: &NSURLSessionTask,
                challenge: &NSURLAuthenticationChallenge,
                handler: &ChallengeHandler,
            ) {
                self.challenge(challenge, handler);
            }

            #[unsafe(method(URLSession:task:didCompleteWithError:))]
            fn complete(&self, _session: &NSURLSession, _task: &NSURLSessionTask, error: Option<&NSError>) {
                self.update(|p| p.on_complete(error.is_some()));
            }
        }

        unsafe impl NSURLSessionDataDelegate for ProbeDelegate {
            #[unsafe(method(URLSession:dataTask:didReceiveResponse:completionHandler:))]
            fn response(
                &self,
                _session: &NSURLSession,
                _task: &NSURLSessionDataTask,
                response: &NSURLResponse,
                handler: &DynBlock<dyn Fn(NSURLSessionResponseDisposition)>,
            ) {
                let http = response.downcast_ref::<NSHTTPURLResponse>().map(|h| code(h.statusCode()));
                let allow = self.update(|p| p.on_response(http));
                handler.call((if allow { NSURLSessionResponseDisposition::Allow } else { NSURLSessionResponseDisposition::Cancel },));
            }

            #[unsafe(method(URLSession:dataTask:didReceiveData:))]
            fn data(&self, _session: &NSURLSession, task: &NSURLSessionDataTask, data: &NSData) {
                let more = self.update(|p| p.on_data(&data.to_vec()));
                if !more {
                    // MAX_BODY reached (or the outcome is fixed): the rest of the body is not downloaded
                    task.cancel();
                }
            }
        }
    );

    impl ProbeDelegate {
        fn new(tx: Sender<ProbeOutcome>) -> Retained<Self> {
            let this = Self::alloc().set_ivars(Ivars { probe: Mutex::new(HttpsProbe::default()), tx: Mutex::new(Some(tx)) });
            // SAFETY: `init` is NSObject's designated initialiser; the ivars are set above.
            unsafe { msg_send![super(this), init] }
        }

        /// Run one event through HttpsProbe and, when it has an outcome, send it (once).
        fn update<R>(&self, f: impl FnOnce(&mut HttpsProbe) -> R) -> R {
            let mut p = self.ivars().probe.lock().unwrap_or_else(|e| e.into_inner());
            let r = f(&mut p);
            if let Some(out) = p.take_outcome() {
                if let Some(tx) = self.ivars().tx.lock().unwrap_or_else(|e| e.into_inner()).take() {
                    let _ = tx.send(out);
                }
            }
            r
        }

        /// Default handling for the server's certificate; every other challenge is cancelled (no credential is offered).
        fn challenge(&self, challenge: &NSURLAuthenticationChallenge, handler: &ChallengeHandler) {
            let method = challenge.protectionSpace().authenticationMethod();
            // SAFETY: Foundation's constant strings, valid for the life of the process.
            let (trust, client_cert): (&NSString, &NSString) =
                unsafe { (NSURLAuthenticationMethodServerTrust, NSURLAuthenticationMethodClientCertificate) };
            let kind = if method.isEqualToString(trust) {
                Challenge::ServerTrust
            } else if method.isEqualToString(client_cert) {
                Challenge::ClientCertificate
            } else {
                Challenge::Other
            };
            let default = self.update(|p| p.on_challenge(kind));
            let disposition = if default {
                NSURLSessionAuthChallengeDisposition::PerformDefaultHandling
            } else {
                NSURLSessionAuthChallengeDisposition::CancelAuthenticationChallenge
            };
            handler.call((disposition, std::ptr::null_mut()));
        }
    }

    /// One `GET` through an ephemeral NSURLSession (system TLS and proxy settings, App Transport Security applies: a
    /// valid certificate is required) with ProbeDelegate: no redirect followed, no credential offered, at most MAX_BODY
    /// bytes read. Returns the status code and the body read, or a status to show.
    pub fn https_get(url: &str, budget: Duration) -> ProbeOutcome {
        let u = NSURL::URLWithString(&NSString::from_str(url)).ok_or_else(|| status("error", "The address is not valid."))?;
        let secs = budget.as_secs_f64();
        let req = NSURLRequest::requestWithURL_cachePolicy_timeoutInterval(&u, NSURLRequestCachePolicy::ReloadIgnoringLocalCacheData, secs);
        let cfg = NSURLSessionConfiguration::ephemeralSessionConfiguration();
        cfg.setTimeoutIntervalForResource(secs);
        let (tx, rx) = std::sync::mpsc::channel::<ProbeOutcome>();
        let delegate = ProbeDelegate::new(tx);
        // SAFETY: a nil queue makes the session create its own serial delegate queue; the delegate is Send + Sync (its
        // state is behind mutexes) and the session retains it until it is invalidated below.
        let session = unsafe {
            NSURLSession::sessionWithConfiguration_delegate_delegateQueue(&cfg, Some(ProtocolObject::from_ref(&*delegate)), None)
        };
        let task = session.dataTaskWithRequest(&req);
        task.resume();
        let out = rx
            .recv_timeout(budget + Duration::from_secs(1))
            .unwrap_or_else(|_| Err(status("down", "Not reachable: no answer in time.")));
        // cancels the task if it still runs and releases the delegate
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
        assert_eq!(parse("https://192.0.2.10:8220").unwrap().url(), "https://192.0.2.10:8220");
        assert_eq!(parse("https://192.0.2.10:443/").unwrap().url(), "https://192.0.2.10");
        assert_eq!(parse("http://127.0.0.1:80/").unwrap().url(), "http://127.0.0.1");
        assert_eq!(parse("https://[2001:db8::1]:8221").unwrap().url(), "https://[2001:db8::1]:8221");
        for bad in [
            "",
            "ftp://192.0.2.1",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "192.0.2.1:8220",
            "https://user:pass@192.0.2.1",
            "https://192.0.2.1/?q=1",
            "https://192.0.2.1/#lc=abc",
            "https://192.0.2.1:0",
            "https://192.0.2.1:99999",
            "https://192.0.2.1:80a",
            "https://192.0.2.1/a b",
            "https://192.0.2.1/<script>",
            "https://192.0.2.1/\"",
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
        std::fs::write(dir.join(CONFIG_FILE), r#"{"v":1,"urls":{"evil":"http://192.0.2.1","content":"javascript:x","finance":"https://192.0.2.7:9"}}"#).unwrap();
        let m = load(&dir);
        assert_eq!(m.len(), 1);
        assert_eq!(m["finance"], "https://192.0.2.7:9");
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

    /// The https path (NSURLSession, macOS) against a local peer that does not speak TLS: a bounded "not reachable",
    /// and the completion handler's answer arrives through the channel (no hang, no crash).
    #[cfg(target_os = "macos")]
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

    // ---- security review of #1146 ----------------------------------------------------------------------------------

    /// L-3: plain http only for this Mac, private network addresses and .local names (range edges included); https
    /// for anything else.
    #[test]
    fn plain_http_is_accepted_only_for_this_mac_and_private_networks() {
        for host in [
            "localhost", "localhost.", "127.0.0.1", "127.255.255.254", "::1", "10.0.0.0", "10.255.255.255", "172.16.0.0",
            "172.31.255.255", "192.168.0.0", "192.168.255.255", "169.254.0.1", "169.254.255.254", "fe80::1", "febf::1",
            "fc00::1", "fdff::1", "::ffff:127.0.0.1", "printer.local", "a.b.local", "printer.local.",
        ] {
            assert!(plain_http_allowed(host), "{host}");
        }
        for host in [
            "192.0.2.1", "198.51.100.7", "203.0.113.9", "172.15.255.255", "172.32.0.0", "169.253.255.255", "192.169.0.0",
            "0.0.0.0", "::", "fec0::1", "2001:db8::1", "::ffff:192.0.2.1", "example.invalid", "local", ".local",
            "localhost.example.invalid", "x.local.example.invalid", "localhostx",
        ] {
            assert!(!plain_http_allowed(host), "{host}");
        }
        for ok in ["http://127.0.0.1:8080", "http://localhost:8220/x", "http://[::1]:8221", "http://[fd00::7]:8080", "http://nas.local"] {
            assert!(parse(ok).is_ok(), "{ok}");
        }
        for ok in ["https://192.0.2.1", "https://apps.example.invalid", "https://[2001:db8::1]"] {
            assert!(parse(ok).is_ok(), "{ok}");
        }
        for bad in ["http://192.0.2.1", "http://198.51.100.7:8220", "http://apps.example.invalid/revenue", "http://[2001:db8::1]:8221"] {
            let e = parse(bad).unwrap_err();
            assert!(e.contains("Use https://"), "{bad}: {e}");
        }
        let dir = tmp_dir("http-policy");
        assert!(set_url(&dir, "revenue", "http://apps.example.invalid").unwrap_err().contains("https://"));
        assert!(!dir.join(CONFIG_FILE).exists(), "nothing saved");
        // an earlier saved plain-http public address no longer loads: the row is back on its default
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join(CONFIG_FILE), r#"{"v":1,"urls":{"revenue":"http://192.0.2.7:8220"}}"#).unwrap();
        assert_eq!(effective_url(&dir, find("revenue").unwrap()), "http://127.0.0.1:8220");
        std::fs::remove_dir_all(&dir).unwrap();
    }

    /// I-2: the address file is written through a new 0600 file under a random name (O_CREAT|O_EXCL, never through a
    /// symlink), fsynced, then renamed; no temporary file is left behind.
    #[cfg(unix)]
    #[test]
    fn the_address_file_is_created_private_exclusive_and_renamed_into_place() {
        use std::os::unix::fs::PermissionsExt;
        let dir = tmp_dir("save");
        set_url(&dir, "revenue", "https://apps.example.invalid").unwrap();
        set_url(&dir, "finance", "https://192.0.2.7").unwrap();
        let names: Vec<String> = std::fs::read_dir(&dir).unwrap().map(|e| e.unwrap().file_name().to_string_lossy().into_owned()).collect();
        assert_eq!(names, [CONFIG_FILE], "only the address file, no temporary file left");
        assert_eq!(std::fs::metadata(dir.join(CONFIG_FILE)).unwrap().permissions().mode() & 0o777, 0o600);
        assert_eq!(load(&dir).len(), 2);

        // write_new_private: a new file is 0600; an existing file and a symlink are refused and left as they are
        let fresh = dir.join("fresh");
        write_new_private(&fresh, b"x").unwrap();
        assert_eq!(std::fs::metadata(&fresh).unwrap().permissions().mode() & 0o777, 0o600);
        assert!(write_new_private(&fresh, b"y").is_err(), "an existing file is not overwritten");
        assert_eq!(std::fs::read(&fresh).unwrap(), b"x");
        let target = dir.join("target");
        std::fs::write(&target, b"keep").unwrap();
        let link = dir.join("link");
        std::os::unix::fs::symlink(&target, &link).unwrap();
        assert!(write_new_private(&link, b"evil").is_err(), "a symlink is not followed");
        assert_eq!(std::fs::read(&target).unwrap(), b"keep");
        let dangling = dir.join("dangling");
        std::os::unix::fs::symlink(dir.join("nowhere"), &dangling).unwrap();
        assert!(write_new_private(&dangling, b"evil").is_err(), "a dangling symlink is not followed either");
        assert!(!dir.join("nowhere").exists());
        std::fs::remove_dir_all(&dir).unwrap();
    }

    /// L-2: an answer at a default (unsaved) address is never shown as "Running."; saving the address, the default
    /// included, confirms the row.
    #[test]
    fn an_answer_at_an_unconfirmed_default_address_is_not_shown_as_this_app_running() {
        let up = unconfirmed_default(classify(200, br#"{"status":"ok","connected":true}"#));
        assert_eq!(up.state, "partial");
        assert!(up.text.contains("not confirmed") && up.text.contains("Save") && !up.text.contains("Running"), "{up:?}");
        assert_eq!(unconfirmed_default(classify(200, br#"{"connected":false}"#)).state, "partial");
        let signin = unconfirmed_default(classify(401, b""));
        assert_eq!(signin.state, "signin");
        assert!(signin.text.contains("not confirmed") && !signin.text.contains("Open it to sign in"), "{signin:?}");
        let redirect = unconfirmed_default(classify(302, b""));
        assert_eq!(redirect.state, "other");
        assert!(redirect.text.contains("not confirmed"), "{redirect:?}");
        assert_eq!(unconfirmed_default(classify(503, b"")), classify(503, b""), "errors are shown as they are");
        assert_eq!(unconfirmed_default(status("down", "Not reachable: x.")), status("down", "Not reachable: x."));

        // through a real probe: the same answer, unconfirmed and confirmed
        let reply = "HTTP/1.1 200 OK\r\nContent-Length: 15\r\n\r\n{\"status\":\"ok\"}";
        let (port, h) = serve_once(reply);
        let s = row_status(&format!("http://127.0.0.1:{port}"), false, Duration::from_secs(3));
        h.join().unwrap();
        assert_eq!(s.state, "partial", "{s:?}");
        let (port, h) = serve_once(reply);
        let s = row_status(&format!("http://127.0.0.1:{port}"), true, Duration::from_secs(3));
        h.join().unwrap();
        assert_eq!((s.state, s.text.as_str()), ("up", "Running."));

        // saving the default address keeps it (confirmed); an empty value forgets it (unconfirmed again)
        let dir = tmp_dir("confirm");
        assert_eq!(set_url(&dir, "finance", "http://127.0.0.1:8231/").unwrap(), "http://127.0.0.1:8231");
        assert_eq!(load(&dir).get("finance").map(String::as_str), Some("http://127.0.0.1:8231"));
        set_url(&dir, "finance", "").unwrap();
        assert!(!load(&dir).contains_key("finance"));
        std::fs::remove_dir_all(&dir).unwrap();
    }

    /// L-5: name resolution is inside the budget; an IP literal needs no lookup.
    #[test]
    fn name_resolution_is_bounded_by_the_budget() {
        let t0 = Instant::now();
        let slow = |_: String, _: u16| -> std::io::Result<Vec<SocketAddr>> {
            std::thread::sleep(Duration::from_secs(3));
            Ok(vec![SocketAddr::from(([192, 0, 2, 1], 80))])
        };
        assert_eq!(resolve_within("apps.example.invalid", 80, Duration::from_millis(200), slow), Err(std::io::ErrorKind::TimedOut));
        assert!(t0.elapsed() < Duration::from_secs(2), "the probe does not wait for the resolver: {:?}", t0.elapsed());

        let fails = |_: String, _: u16| -> std::io::Result<Vec<SocketAddr>> { Err(std::io::Error::other("no such host")) };
        assert_eq!(resolve_within("apps.example.invalid", 80, Duration::from_secs(1), fails), Err(std::io::ErrorKind::NotFound));
        let empty = |_: String, _: u16| -> std::io::Result<Vec<SocketAddr>> { Ok(Vec::new()) };
        assert_eq!(resolve_within("apps.example.invalid", 80, Duration::from_secs(1), empty), Err(std::io::ErrorKind::NotFound));
        let fast = |h: String, p: u16| -> std::io::Result<Vec<SocketAddr>> {
            assert_eq!(h, "apps.example.invalid");
            Ok(vec![SocketAddr::from(([192, 0, 2, 9], p))])
        };
        assert_eq!(resolve_within("apps.example.invalid", 8220, Duration::from_secs(1), fast), Ok(vec![SocketAddr::from(([192, 0, 2, 9], 8220))]));

        let never = |_: String, _: u16| -> std::io::Result<Vec<SocketAddr>> { panic!("an IP literal is not looked up") };
        assert_eq!(resolve_within("127.0.0.1", 8080, Duration::from_millis(1), never), Ok(vec![SocketAddr::from(([127, 0, 0, 1], 8080))]));
        assert_eq!(resolve_within("::1", 8080, Duration::from_millis(1), never), Ok(vec!["[::1]:8080".parse().unwrap()]));
    }

    /// L-4: the decisions of the https probe's delegate: a redirect ends the probe (not followed), only the server's
    /// certificate gets default handling, at most MAX_BODY bytes are read and the task is cancelled at the cap.
    #[test]
    fn the_https_probe_follows_no_redirect_offers_no_credential_and_stops_at_the_body_cap() {
        // a redirect: ends with the 3xx, shown as "redirects elsewhere"; what follows changes nothing
        let mut p = HttpsProbe::default();
        p.on_redirect(302);
        assert!(!p.on_response(Some(302)));
        assert!(!p.on_data(b"<html>login</html>"));
        p.on_complete(true);
        let (code, body) = p.take_outcome().unwrap().unwrap();
        assert_eq!((code, body.len()), (302, 0));
        let s = classify(code, &body);
        assert_eq!(s.state, "other");
        assert!(s.text.contains("Redirects elsewhere"), "{s:?}");
        assert!(p.take_outcome().is_none(), "one outcome only");

        // challenges: server trust gets default handling and decides nothing; everything else is cancelled
        let mut p = HttpsProbe::default();
        assert!(p.on_challenge(Challenge::ServerTrust));
        assert!(p.take_outcome().is_none());
        assert!(!p.on_challenge(Challenge::Other), "Basic/Digest/NTLM/Negotiate are cancelled");
        assert_eq!(p.take_outcome().unwrap().unwrap_err().state, "signin");
        let mut p = HttpsProbe::default();
        assert!(!p.on_challenge(Challenge::ClientCertificate));
        let s = p.take_outcome().unwrap().unwrap_err();
        assert_eq!(s.state, "signin");
        assert!(s.text.contains("client certificate"), "{s:?}");

        // the body cap: reading stops at exactly MAX_BODY bytes
        let mut p = HttpsProbe::default();
        assert!(p.on_response(Some(200)));
        assert!(p.on_data(&vec![b'a'; MAX_BODY - 10]));
        assert!(p.take_outcome().is_none());
        assert!(!p.on_data(&[b'b'; 100]), "cancel at the cap");
        let (code, body) = p.take_outcome().unwrap().unwrap();
        assert_eq!((code, body.len()), (200, MAX_BODY));
        p.on_complete(true); // the cancellation's completion
        assert!(p.take_outcome().is_none());

        // an ordinary answer
        let mut p = HttpsProbe::default();
        assert!(p.on_response(Some(200)));
        assert!(p.on_data(br#"{"status":"ok"}"#));
        p.on_complete(false);
        let (code, body) = p.take_outcome().unwrap().unwrap();
        assert_eq!(classify(code, &body).state, "up");

        // not HTTP, and a failed connection
        let mut p = HttpsProbe::default();
        assert!(!p.on_response(None));
        assert_eq!(p.take_outcome().unwrap().unwrap_err().state, "error");
        let mut p = HttpsProbe::default();
        p.on_complete(true);
        assert_eq!(p.take_outcome().unwrap().unwrap_err().state, "down");
    }

    #[test]
    fn extra_addresses_are_parsed_again_and_bounded() {
        let out: serde_json::Value = serde_json::from_str(&urls_status_json(&["ftp://x".to_string(), "http://198.51.100.7:80".to_string()]).unwrap()).unwrap();
        let rows = out.as_array().unwrap();
        assert_eq!(rows.len(), 2);
        for r in rows {
            assert_eq!(r["state"], "error", "{r}");
        }
        assert_eq!(rows[0]["url"], "ftp://x");
        let many: Vec<String> = (0..=MAX_PROBED_URLS).map(|i| format!("http://127.0.0.1:{}", 1000 + i)).collect();
        assert!(urls_status_json(&many).is_err());
        assert_eq!(urls_status_json(&[]).unwrap(), "[]");
    }
}
