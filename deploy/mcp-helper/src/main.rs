//! rails-mcp: the desktop app's MCP helper (rAIls Apps, Agentic Apps). A standard MCP server on stdio (newline-delimited JSON-RPC 2.0) that forwards every message
//! to the app's MCP Streamable-HTTP endpoint on loopback. It is what Claude Desktop, and any client that starts local MCP servers,
//! runs to reach the app. It ships in every desktop build beside the app's server (macOS Contents/MacOS/rails-mcp, Linux
//! /usr/bin/rails-mcp, Windows rails-mcp.exe in the install folder) and needs no Node.js or other runtime. In the Mac App Store build it
//! runs in its OWN App Sandbox (network client only: it reads no file, and it does not rely on a sandboxed parent).
//!
//! It adds no authority and keeps no state:
//!   * the token comes from the environment (RAILS_TOKEN, put in the client's settings when the person connected the agent in the
//!     app), or, where the app keeps it in a private file (every build but the Mac App Store one), from that file (RAILS_TOKEN_FILE,
//!     read once at start); it is never printed or logged;
//!   * the app listens for agents on a stable loopback port (the first free of 47615, 47616, 47617: agentic_os/local_agents.py
//!     AGENT_PORTS). Before the token is sent anywhere, the port must prove it is the app that issued it:
//!     GET /api/agent-gateway/hello?kid=<first 16 hex of sha256(token)>&nonce=<random> is answered with
//!     HMAC-SHA256(key = sha256(token), "rails-agent-hello/1|<nonce>|<port>"). Another process on the port cannot answer, and
//!     relaying the question to the app's real port gives a proof for the wrong port. The hello and the request that carries the
//!     token go over ONE kept-alive connection, so the peer that proved itself is the one that receives the token (a program that
//!     takes the port between the two never sees it). An answer the helper cannot read (too large, a broken chunk, no length) means
//!     "not the app": the helper moves to the next port and sends nothing;
//!   * every tool list and call is the app's governed gateway answering (permission, budget, approval, audit); a denial is passed on
//!     unchanged, and a revoked agent is refused by the app on its next message.
//! When the app is not running, `initialize` is still answered (so the client shows the server) and every other request gets a
//! JSON-RPC error that says, in words, to open the app.

use std::io::{self, BufRead, Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::time::Duration;

const PORTS: [u16; 3] = [47615, 47616, 47617];
const MCP_PATH: &str = "/api/agent-gateway/mcp-http";
const HELLO_PATH: &str = "/api/agent-gateway/hello";
const HELLO_CONTEXT: &str = "rails-agent-hello/1|";
const TOKEN_PREFIX: &str = "rla_";
const MAX_RESPONSE: usize = 16 * 1024 * 1024;
/// The app's hello answer is about 110 bytes; anything larger is not the app.
const MAX_HELLO: usize = 1024;
const MAX_HEAD: usize = 16 * 1024;
const PROTOCOLS: [&str; 4] = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];
const VERSION: &str = env!("CARGO_PKG_VERSION");

fn log(msg: &str) {
    let _ = writeln!(io::stderr(), "[rails-mcp] {msg}");
}

// ── SHA-256 and HMAC-SHA256 (FIPS 180-4, RFC 2104) ──────────────────────────────────────────────────────────────────────

const K: [u32; 64] = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be,
    0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa,
    0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85,
    0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3,
    0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f,
    0x682e6ff3, 0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

fn sha256(data: &[u8]) -> [u8; 32] {
    let mut h: [u32; 8] = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];
    let mut msg = data.to_vec();
    let bits = (data.len() as u64).wrapping_mul(8);
    msg.push(0x80);
    while msg.len() % 64 != 56 {
        msg.push(0);
    }
    msg.extend_from_slice(&bits.to_be_bytes());
    for block in msg.chunks(64) {
        let mut w = [0u32; 64];
        for i in 0..16 {
            w[i] = u32::from_be_bytes([block[4 * i], block[4 * i + 1], block[4 * i + 2], block[4 * i + 3]]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16].wrapping_add(s0).wrapping_add(w[i - 7]).wrapping_add(s1);
        }
        let (mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh) = (h[0], h[1], h[2], h[3], h[4], h[5], h[6], h[7]);
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ (!e & g);
            let t1 = hh.wrapping_add(s1).wrapping_add(ch).wrapping_add(K[i]).wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let t2 = s0.wrapping_add(maj);
            hh = g;
            g = f;
            f = e;
            e = d.wrapping_add(t1);
            d = c;
            c = b;
            b = a;
            a = t1.wrapping_add(t2);
        }
        for (x, y) in h.iter_mut().zip([a, b, c, d, e, f, g, hh]) {
            *x = x.wrapping_add(y);
        }
    }
    let mut out = [0u8; 32];
    for (i, v) in h.iter().enumerate() {
        out[4 * i..4 * i + 4].copy_from_slice(&v.to_be_bytes());
    }
    out
}

fn hmac_sha256(key: &[u8], msg: &[u8]) -> [u8; 32] {
    let mut k = [0u8; 64];
    if key.len() > 64 {
        k[..32].copy_from_slice(&sha256(key));
    } else {
        k[..key.len()].copy_from_slice(key);
    }
    let mut inner: Vec<u8> = k.iter().map(|b| b ^ 0x36).collect();
    inner.extend_from_slice(msg);
    let mut outer: Vec<u8> = k.iter().map(|b| b ^ 0x5c).collect();
    outer.extend_from_slice(&sha256(&inner));
    sha256(&outer)
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

fn ct_eq(a: &[u8], b: &[u8]) -> bool {
    a.len() == b.len() && a.iter().zip(b).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}

fn nonce() -> Option<String> {
    let mut buf = [0u8; 24];
    os_random(&mut buf)?;
    Some(hex(&buf))
}

/// The operating system's random numbers: /dev/urandom on macOS and Linux.
#[cfg(not(windows))]
fn os_random(buf: &mut [u8]) -> Option<()> {
    std::fs::File::open("/dev/urandom").and_then(|mut f| f.read_exact(buf)).ok()
}

/// The operating system's random numbers on Windows: RtlGenRandom (advapi32 SystemFunction036), which needs no crate.
#[cfg(windows)]
fn os_random(buf: &mut [u8]) -> Option<()> {
    #[link(name = "advapi32")]
    extern "system" {
        #[link_name = "SystemFunction036"]
        fn rtl_gen_random(buffer: *mut u8, length: u32) -> u8;
    }
    let len = u32::try_from(buf.len()).ok()?;
    // SAFETY: the buffer is valid for `len` bytes and RtlGenRandom writes at most that many.
    (unsafe { rtl_gen_random(buf.as_mut_ptr(), len) } != 0).then_some(())
}

// ── a minimal reader of the top level of one JSON object (the id, the method, a string field) ─────────────────────────

fn skip_ws(b: &[u8], mut i: usize) -> usize {
    while i < b.len() && matches!(b[i], b' ' | b'\t' | b'\r' | b'\n') {
        i += 1;
    }
    i
}

/// The end (exclusive) of the JSON string that starts at `i` (a '"'), or None.
fn string_end(b: &[u8], mut i: usize) -> Option<usize> {
    i += 1;
    while i < b.len() {
        match b[i] {
            b'\\' => i += 2,
            b'"' => return Some(i + 1),
            _ => i += 1,
        }
    }
    None
}

/// The end (exclusive) of the JSON value that starts at `i`, or None.
fn value_end(b: &[u8], i: usize) -> Option<usize> {
    match *b.get(i)? {
        b'"' => string_end(b, i),
        b'{' | b'[' => {
            let mut depth = 0usize;
            let mut j = i;
            while j < b.len() {
                match b[j] {
                    b'"' => {
                        j = string_end(b, j)?;
                        continue;
                    }
                    b'{' | b'[' => depth += 1,
                    b'}' | b']' => {
                        depth -= 1;
                        if depth == 0 {
                            return Some(j + 1);
                        }
                    }
                    _ => {}
                }
                j += 1;
            }
            None
        }
        _ => {
            let mut j = i;
            while j < b.len() && !matches!(b[j], b',' | b'}' | b']' | b' ' | b'\t' | b'\r' | b'\n') {
                j += 1;
            }
            (j > i).then_some(j)
        }
    }
}

/// The raw JSON text of `key` at the top level of the object `text`, or None (not an object, no such key, malformed).
fn top_level(text: &str, key: &str) -> Option<String> {
    let b = text.as_bytes();
    let mut i = skip_ws(b, 0);
    if b.get(i) != Some(&b'{') {
        return None;
    }
    i = skip_ws(b, i + 1);
    if b.get(i) == Some(&b'}') {
        return None;
    }
    loop {
        if b.get(i) != Some(&b'"') {
            return None;
        }
        let k_end = string_end(b, i)?;
        let k = &text[i + 1..k_end - 1];
        i = skip_ws(b, k_end);
        if b.get(i) != Some(&b':') {
            return None;
        }
        i = skip_ws(b, i + 1);
        let v_end = value_end(b, i)?;
        if k == key {
            return Some(text[i..v_end].to_string());
        }
        i = skip_ws(b, v_end);
        match b.get(i) {
            Some(b',') => i = skip_ws(b, i + 1),
            _ => return None,
        }
    }
}

/// The id of a JSON-RPC REQUEST (it has a method and a non-null id), as raw JSON; None for a notification, a response or a batch.
fn request_id(line: &str) -> Option<String> {
    top_level(line, "method")?;
    top_level(line, "id").filter(|v| v != "null")
}

fn json_string(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

fn error_reply(id: &str, code: i32, message: &str) -> String {
    format!("{{\"jsonrpc\":\"2.0\",\"id\":{id},\"error\":{{\"code\":{code},\"message\":{}}}}}", json_string(message))
}

// ── HTTP/1.1 on loopback ───────────────────────────────────────────────────────────────────────────────────────────────

struct Reply {
    status: u16,
    body: Vec<u8>,
}

enum HttpError {
    Unreachable,
    Broken(String),
}

enum Chunked {
    /// The body, and how many bytes of the input it took.
    Done(Vec<u8>, usize),
    /// Not all of it has arrived yet.
    More,
    /// Malformed, or larger than allowed.
    Bad,
}

/// Decode a chunked body at the start of `raw`. Every size is checked before it is used (a size near usize::MAX must neither wrap
/// nor panic), and a body larger than `max` is refused.
fn dechunk(raw: &[u8], max: usize) -> Chunked {
    let mut out = Vec::new();
    let mut at = 0usize;
    loop {
        let rest = &raw[at..];
        let Some(line_len) = rest.windows(2).position(|w| w == b"\r\n") else {
            return if rest.len() > 256 { Chunked::Bad } else { Chunked::More };
        };
        let Ok(line) = std::str::from_utf8(&rest[..line_len]) else { return Chunked::Bad };
        let digits = line.split(';').next().unwrap_or("").trim();
        if digits.is_empty() || digits.len() > 16 {
            return Chunked::Bad;
        }
        let Ok(size) = usize::from_str_radix(digits, 16) else { return Chunked::Bad };
        if size > max || out.len().checked_add(size).map_or(true, |total| total > max) {
            return Chunked::Bad;
        }
        let start = at + line_len + 2;
        if size == 0 {
            // no trailers: the last chunk is followed by an empty line
            return match raw.get(start..start + 2) {
                None => Chunked::More,
                Some(b"\r\n") => Chunked::Done(out, start + 2),
                Some(_) => Chunked::Bad,
            };
        }
        let Some(end) = start.checked_add(size).and_then(|e| e.checked_add(2)) else { return Chunked::Bad };
        if raw.len() < end {
            return Chunked::More;
        }
        if &raw[end - 2..end] != b"\r\n" {
            return Chunked::Bad;
        }
        out.extend_from_slice(&raw[start..start + size]);
        at = end;
    }
}

/// One connection to a loopback port. The hello and the request that carries the token use the SAME connection (kept alive between
/// them), so the token goes only to the peer that proved it is the app.
struct Conn {
    s: TcpStream,
    port: u16,
    buf: Vec<u8>,
    reusable: bool,
}

impl Conn {
    fn open(port: u16) -> Result<Conn, HttpError> {
        let addr = SocketAddr::from(([127, 0, 0, 1], port));
        let s = TcpStream::connect_timeout(&addr, Duration::from_secs(3)).map_err(|_| HttpError::Unreachable)?;
        let _ = s.set_write_timeout(Some(Duration::from_secs(30)));
        Ok(Conn { s, port, buf: Vec::new(), reusable: true })
    }

    /// Read more of the answer; false at the end of the stream.
    fn fill(&mut self) -> Result<bool, HttpError> {
        let mut chunk = [0u8; 16384];
        match self.s.read(&mut chunk) {
            Ok(0) => Ok(false),
            Ok(n) => {
                self.buf.extend_from_slice(&chunk[..n]);
                Ok(true)
            }
            Err(e) => Err(HttpError::Broken(e.kind().to_string())),
        }
    }

    /// Send one request and read its answer, at most `max` bytes of body. `keep_alive` asks the peer to keep the connection open for
    /// the next request; `need_length` refuses an answer whose end is only the end of the stream (the app always says its length).
    fn exchange(&mut self, method: &str, path: &str, headers: &[(&str, &str)], body: &[u8], keep_alive: bool, timeout: Duration,
                max: usize, need_length: bool) -> Result<Reply, HttpError> {
        if !self.reusable {
            return Err(HttpError::Broken("the connection was closed".into()));
        }
        let _ = self.s.set_read_timeout(Some(timeout));
        let port = self.port;
        let connection = if keep_alive { "keep-alive" } else { "close" };
        let mut head = format!("{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUser-Agent: rails-mcp/{VERSION}\r\nConnection: {connection}\r\n");
        for (k, v) in headers {
            head.push_str(&format!("{k}: {v}\r\n"));
        }
        if method == "POST" {
            head.push_str(&format!("Content-Length: {}\r\n", body.len()));
        }
        head.push_str("\r\n");
        let mut out = head.into_bytes();
        out.extend_from_slice(body);
        self.s.write_all(&out).map_err(|e| HttpError::Broken(e.kind().to_string()))?;
        if !keep_alive {
            self.reusable = false;
        }
        self.read_reply(max, need_length)
    }

    fn read_reply(&mut self, max: usize, need_length: bool) -> Result<Reply, HttpError> {
        let split = loop {
            if let Some(p) = self.buf.windows(4).position(|w| w == b"\r\n\r\n") {
                break p;
            }
            if self.buf.len() > MAX_HEAD {
                return Err(HttpError::Broken("the answer's head was too large".into()));
            }
            if !self.fill()? {
                return Err(HttpError::Broken("the connection closed before an answer".into()));
            }
        };
        let head = String::from_utf8_lossy(&self.buf[..split]).to_string();
        let mut lines = head.split("\r\n");
        let status_line = lines.next().unwrap_or("");
        let status = status_line.split_whitespace().nth(1).and_then(|c| c.parse::<u16>().ok()).ok_or_else(|| HttpError::Broken("no status".into()))?;
        let mut length: Option<usize> = None;
        let mut chunked = false;
        let mut close = !status_line.starts_with("HTTP/1.1 ");
        for l in lines {
            let Some((k, v)) = l.split_once(':') else { continue };
            let (k, v) = (k.trim().to_ascii_lowercase(), v.trim().to_ascii_lowercase());
            match k.as_str() {
                "content-length" => {
                    let n = v.parse::<usize>().map_err(|_| HttpError::Broken("a bad length".into()))?;
                    if length.is_some_and(|m| m != n) {
                        return Err(HttpError::Broken("two lengths".into()));
                    }
                    length = Some(n);
                }
                "transfer-encoding" => chunked = v.contains("chunked"),
                "connection" => close = close || v.contains("close"),
                _ => {}
            }
        }
        let start = split + 4;
        let body = if chunked {
            loop {
                match dechunk(&self.buf[start..], max) {
                    Chunked::Done(b, used) => {
                        self.buf.drain(..start + used);
                        break b;
                    }
                    Chunked::Bad => return Err(HttpError::Broken("a broken or too large chunked answer".into())),
                    Chunked::More => {
                        if !self.fill()? {
                            return Err(HttpError::Broken("the connection closed in the middle of an answer".into()));
                        }
                    }
                }
            }
        } else if let Some(n) = length {
            if n > max {
                return Err(HttpError::Broken("the answer was too large".into()));
            }
            while self.buf.len() - start < n {
                if !self.fill()? {
                    return Err(HttpError::Broken("the connection closed in the middle of an answer".into()));
                }
            }
            let b = self.buf[start..start + n].to_vec();
            self.buf.drain(..start + n);
            b
        } else if need_length {
            return Err(HttpError::Broken("an answer without a length".into()));
        } else {
            // the end of the answer is the end of the stream
            close = true;
            while self.fill()? {
                if self.buf.len() - start > max {
                    return Err(HttpError::Broken("the answer was too large".into()));
                }
            }
            let b = self.buf[start..].to_vec();
            self.buf.clear();
            b
        };
        if close {
            self.reusable = false;
        }
        Ok(Reply { status, body })
    }
}

// ── finding the app, and forwarding ─────────────────────────────────────────────────────────────────────────────────────

struct Helper {
    token: String,
    ports: Vec<u16>,
    timeout: Duration,
}

impl Helper {
    /// A connection to the app that issued this token, proven on that connection before the token is sent over it.
    fn find_app(&self) -> Result<Conn, String> {
        let key = sha256(self.token.as_bytes());
        let kid = &hex(&key)[..16];
        let mut answered = false;
        for &port in &self.ports {
            let Some(n) = nonce() else { return Err("no random numbers are available on this computer".into()) };
            let path = format!("{HELLO_PATH}?kid={kid}&nonce={n}");
            let mut conn = match Conn::open(port) {
                Ok(c) => c,
                Err(_) => continue,
            };
            answered = true;
            match conn.exchange("GET", &path, &[("Accept", "application/json")], b"", true, Duration::from_secs(5), MAX_HELLO, true) {
                Err(HttpError::Unreachable) => continue,
                Err(HttpError::Broken(why)) => {
                    log(&format!("port {port} answered in a way the helper cannot read ({why}); it is not treated as the app and nothing was sent to it"));
                }
                Ok(r) if r.status != 200 => continue,
                Ok(r) => {
                    let text = String::from_utf8_lossy(&r.body).to_string();
                    let got = top_level(&text, "proof").unwrap_or_default();
                    let want = format!("\"{}\"", hex(&hmac_sha256(&key, format!("{HELLO_CONTEXT}{n}|{port}").as_bytes())));
                    if !ct_eq(got.as_bytes(), want.as_bytes()) {
                        log(&format!("port {port} answered but could not prove it is the rAIls app that issued this token; nothing was sent to it"));
                    } else if conn.reusable {
                        return Ok(conn);
                    } else {
                        log(&format!("port {port} proved it is the app but closed the connection; nothing was sent to it"));
                    }
                }
            }
        }
        Err(if answered {
            "the app on this computer does not know this agent: it was disconnected, or its permissions ended. Connect it again in \
             the app (Agents, Connect) and put the new settings in this client"
                .into()
        } else {
            "the app is not running on this computer: open it, then try again".into()
        })
    }

    fn forward(&self, line: &str) -> Result<Option<String>, String> {
        let mut conn = self.find_app()?;
        let auth = format!("Bearer {}", self.token);
        let headers = [("Authorization", auth.as_str()), ("Content-Type", "application/json"), ("Accept", "application/json, text/event-stream")];
        match conn.exchange("POST", MCP_PATH, &headers, line.as_bytes(), false, self.timeout, MAX_RESPONSE, false) {
            Ok(r) if r.status == 202 => Ok(None),
            Ok(r) if r.status == 200 => {
                let text = String::from_utf8_lossy(&r.body).replace(['\r', '\n'], "");
                Ok(Some(text))
            }
            Ok(r) if r.status == 401 || r.status == 403 => Err("the app refused this agent: it was disconnected, or its \
                permissions ended. Connect it again in the app (Agents, Connect)"
                .into()),
            Ok(r) => Err(format!("the app answered HTTP {}", r.status)),
            Err(HttpError::Unreachable) => Err("the app stopped: open it, then try again".into()),
            Err(HttpError::Broken(why)) => Err(format!("the connection to the app failed ({why})")),
        }
    }
}

fn local_initialize(id: &str, line: &str) -> String {
    let asked = top_level(line, "params").and_then(|p| top_level(&p, "protocolVersion")).unwrap_or_default();
    let version = PROTOCOLS.iter().find(|v| asked == format!("\"{v}\"")).unwrap_or(&PROTOCOLS[1]);
    format!(
        "{{\"jsonrpc\":\"2.0\",\"id\":{id},\"result\":{{\"protocolVersion\":\"{version}\",\"capabilities\":{{\"tools\":{{\"listChanged\":false}}}},\
         \"serverInfo\":{{\"name\":\"rails-mcp\",\"version\":\"{VERSION}\"}},\"instructions\":{}}}}}",
        json_string("The app is not reachable right now. Open it on this computer; its tools then appear here.")
    )
}

fn ports_from_env() -> Vec<u16> {
    match std::env::var("RAILS_AGENT_PORTS") {
        Ok(v) if !v.trim().is_empty() => {
            let p: Vec<u16> = v.split(',').filter_map(|x| x.trim().parse::<u16>().ok()).filter(|p| *p >= 1024).take(8).collect();
            if p.is_empty() {
                PORTS.to_vec()
            } else {
                p
            }
        }
        _ => PORTS.to_vec(),
    }
}

/// The token: RAILS_TOKEN when it is set, else the first line of the file RAILS_TOKEN_FILE names (at most 4 KiB read). Empty when neither
/// gives one; the caller then says so.
/// The token: from the file the app configured (`RAILS_TOKEN_FILE`) when one is named, else from `RAILS_TOKEN` (the Store build, which
/// writes no file). A file that is named wins even when `RAILS_TOKEN` is set too: a client passes its own inherited environment to the
/// servers it starts, and a `RAILS_TOKEN` exported for something else (another agent, another tool) must not replace the agent the app
/// connected. A named file that cannot be read gives no token, never the environment's.
fn token_from_env(token: Option<String>, file: Option<std::ffi::OsString>) -> String {
    let Some(path) = file.filter(|p| !p.is_empty()) else { return token.unwrap_or_default().trim().to_string() };
    let Ok(f) = std::fs::File::open(path) else { return String::new() };
    let mut buf = String::new();
    if f.take(4096).read_to_string(&mut buf).is_err() {
        return String::new();
    }
    buf.lines().next().unwrap_or("").trim().to_string()
}

fn main() {
    let token = token_from_env(std::env::var("RAILS_TOKEN").ok(), std::env::var_os("RAILS_TOKEN_FILE"));
    let timeout_ms = std::env::var("RAILS_TIMEOUT_MS").ok().and_then(|v| v.parse::<u64>().ok()).unwrap_or(120_000).clamp(1_000, 600_000);
    let helper = Helper { token, ports: ports_from_env(), timeout: Duration::from_millis(timeout_ms) };
    let token_problem = if helper.token.is_empty() {
        Some("RAILS_TOKEN is not set (nor a readable RAILS_TOKEN_FILE): connect this agent in the app (Agents, Connect) and paste the settings it shows")
    } else if !helper.token.starts_with(TOKEN_PREFIX) || helper.token.len() > 200 || helper.token.chars().any(|c| !c.is_ascii_graphic()) {
        Some("RAILS_TOKEN is not a token the app issued: connect this agent again in the app and paste the settings it shows")
    } else {
        None
    };
    if let Some(p) = token_problem {
        log(p);
    }
    let stdin = io::stdin();
    let mut stdout = io::stdout();
    let mut input = stdin.lock();
    let mut raw = Vec::new();
    loop {
        raw.clear();
        match input.read_until(b'\n', &mut raw) {
            Ok(0) | Err(_) => break,
            Ok(_) => {}
        }
        // a line that is not UTF-8 is answered with a JSON-RPC parse error and the session goes on (it used to end silently)
        let Ok(text) = std::str::from_utf8(&raw) else {
            let e = error_reply("null", -32700, "parse error: the request is not UTF-8 text");
            if stdout.write_all(e.as_bytes()).and_then(|_| stdout.write_all(b"\n")).and_then(|_| stdout.flush()).is_err() {
                break;
            }
            continue;
        };
        let line = text.trim();
        if line.is_empty() {
            continue;
        }
        let id = request_id(line);
        let is_initialize = top_level(line, "method").as_deref() == Some("\"initialize\"");
        let answer = match token_problem {
            Some(p) => match (&id, is_initialize) {
                (Some(id), true) => Some(local_initialize(id, line)),
                (Some(id), false) => Some(error_reply(id, -32002, p)),
                (None, _) => None,
            },
            None => match helper.forward(line) {
                Ok(a) => a,
                Err(why) => {
                    log(&why);
                    match (&id, is_initialize) {
                        (Some(id), true) => Some(local_initialize(id, line)),
                        (Some(id), false) => Some(error_reply(id, -32002, &why)),
                        (None, _) if line.trim_start().starts_with('[') => Some(error_reply("null", -32002, &why)),
                        (None, _) => None,
                    }
                }
            },
        };
        if let Some(a) = answer {
            if stdout.write_all(a.as_bytes()).and_then(|_| stdout.write_all(b"\n")).and_then(|_| stdout.flush()).is_err() {
                break;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_token_comes_from_the_environment_or_from_the_file_it_names() {
        let dir = std::env::temp_dir().join(format!("rails-mcp-test-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let f = dir.join("agent.token");
        std::fs::write(&f, "rla_fromfile\n").unwrap();
        // the file the app configured wins over a RAILS_TOKEN inherited from the client's environment (review F4)
        assert_eq!(token_from_env(Some(" rla_env ".into()), Some(f.clone().into_os_string())), "rla_fromfile");
        assert_eq!(token_from_env(Some("rla_env".into()), Some(dir.join("missing").into_os_string())), "");
        assert_eq!(token_from_env(Some(" rla_env ".into()), None), "rla_env");
        assert_eq!(token_from_env(Some("rla_env".into()), Some("".into())), "rla_env");
        assert_eq!(token_from_env(None, Some(f.clone().into_os_string())), "rla_fromfile");
        assert_eq!(token_from_env(Some("".into()), Some(f.clone().into_os_string())), "rla_fromfile");
        assert_eq!(token_from_env(None, Some(dir.join("missing").into_os_string())), "");
        assert_eq!(token_from_env(None, None), "");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn sha256_and_hmac_match_the_published_vectors() {
        assert_eq!(hex(&sha256(b"")), "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");
        assert_eq!(hex(&sha256(b"abc")), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
        let long = b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq";
        assert_eq!(hex(&sha256(long)), "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1");
        // RFC 4231 test cases 1 and 2
        assert_eq!(hex(&hmac_sha256(&[0x0b; 20], b"Hi There")), "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7");
        assert_eq!(hex(&hmac_sha256(b"Jefe", b"what do ya want for nothing?")), "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843");
        // a key longer than the block (RFC 4231 test case 6)
        assert_eq!(
            hex(&hmac_sha256(&[0xaa; 131], b"Test Using Larger Than Block-Size Key - Hash Key First")),
            "60e431591ee0b67f0d8a26aacbf5b77f8e0bc6213728c5140546040f0ee37f54"
        );
    }

    #[test]
    fn the_top_level_reader_finds_ids_and_ignores_nested_ones() {
        assert_eq!(request_id(r#"{"jsonrpc":"2.0","id":7,"method":"tools/list"}"#).as_deref(), Some("7"));
        assert_eq!(request_id(r#"{"params":{"id":9,"x":"}\"{"},"method":"m","id":"a\"b"}"#).as_deref(), Some(r#""a\"b""#));
        assert_eq!(request_id(r#"{"jsonrpc":"2.0","method":"notifications/initialized"}"#), None);
        assert_eq!(request_id(r#"{"jsonrpc":"2.0","method":"x","id":null}"#), None);
        assert_eq!(request_id(r#"{"jsonrpc":"2.0","id":3,"result":{}}"#), None); // a response, not a request
        assert_eq!(request_id(r#"[{"jsonrpc":"2.0","id":1,"method":"ping"}]"#), None);
        assert_eq!(request_id("{not json"), None);
        assert_eq!(top_level(r#"{ "proof" : "ab12" , "schema":"s"}"#, "proof").as_deref(), Some("\"ab12\""));
    }

    #[test]
    fn error_replies_are_one_line_of_json_rpc() {
        let e = error_reply("\"x\"", -32002, "line one\nsays \"no\"");
        assert_eq!(e, r#"{"jsonrpc":"2.0","id":"x","error":{"code":-32002,"message":"line one\nsays \"no\""}}"#);
        let init = local_initialize("1", r#"{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}"#);
        assert!(init.contains("\"protocolVersion\":\"2025-03-26\"") && !init.contains('\n'));
    }

    fn done(c: Chunked) -> Option<(Vec<u8>, usize)> {
        match c {
            Chunked::Done(b, n) => Some((b, n)),
            _ => None,
        }
    }

    #[test]
    fn chunked_answers_are_decoded_and_bad_sizes_are_refused_without_a_panic() {
        let raw = b"4\r\nWiki\r\n5;x=y\r\npedia\r\n0\r\n\r\nNEXT";
        assert_eq!(done(dechunk(raw, 100)), Some((b"Wikipedia".to_vec(), raw.len() - 4)));
        assert!(matches!(dechunk(b"ff\r\nshort", 1000), Chunked::More));
        assert!(matches!(dechunk(b"4\r\nWiki\r\n0\r\n", 100), Chunked::More));
        // a size that would wrap (the overflow a squatter can send) and sizes above the cap: refused, never a panic
        assert!(matches!(dechunk(b"ffffffffffffffff\r\nx\r\n0\r\n\r\n", MAX_RESPONSE), Chunked::Bad));
        assert!(matches!(dechunk(b"fffffffffffffffff\r\nx\r\n", MAX_RESPONSE), Chunked::Bad));
        assert!(matches!(dechunk(b"401\r\n", MAX_HELLO), Chunked::Bad));
        assert!(matches!(dechunk(b"200\r\n", 0x300), Chunked::More));
        assert!(matches!(dechunk(b"4\r\nWikiXX0\r\n\r\n", 100), Chunked::Bad));
        assert!(matches!(dechunk(b"zz\r\n", 100), Chunked::Bad));
        assert!(matches!(dechunk(&[b'1'; 300], 100), Chunked::Bad));
    }

    use std::net::TcpListener;
    use std::sync::{Arc, Mutex};

    /// (connection number, "METHOD target", whether the request carried the token)
    type Seen = Arc<Mutex<Vec<(usize, String, bool)>>>;

    fn read_request(s: &mut TcpStream, buf: &mut Vec<u8>) -> Option<(String, Vec<u8>)> {
        let split = loop {
            if let Some(p) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
                break p;
            }
            let mut c = [0u8; 4096];
            match s.read(&mut c) {
                Ok(0) | Err(_) => return None,
                Ok(n) => buf.extend_from_slice(&c[..n]),
            }
        };
        let head = String::from_utf8_lossy(&buf[..split]).to_string();
        let len = head.lines().find_map(|l| l.to_ascii_lowercase().strip_prefix("content-length:").map(|v| v.trim().parse::<usize>().unwrap())).unwrap_or(0);
        while buf.len() < split + 4 + len {
            let mut c = [0u8; 4096];
            match s.read(&mut c) {
                Ok(0) | Err(_) => return None,
                Ok(n) => buf.extend_from_slice(&c[..n]),
            }
        }
        let body = buf[split + 4..split + 4 + len].to_vec();
        buf.drain(..split + 4 + len);
        Some((head, body))
    }

    /// A stand-in for the app: it knows the token, proves itself on the hello and answers MCP, on kept-alive connections.
    fn fake_app(token: &str) -> (u16, Seen) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let seen: Seen = Arc::new(Mutex::new(Vec::new()));
        let (token, log) = (token.to_string(), seen.clone());
        std::thread::spawn(move || {
            for (i, stream) in listener.incoming().enumerate() {
                let Ok(mut s) = stream else { continue };
                let (token, log) = (token.clone(), log.clone());
                std::thread::spawn(move || {
                    let mut buf = Vec::new();
                    while let Some((head, _body)) = read_request(&mut s, &mut buf) {
                        let mut words = head.split_whitespace();
                        let (method, target) = (words.next().unwrap().to_string(), words.next().unwrap().to_string());
                        log.lock().unwrap().push((i, format!("{method} {target}"), head.contains(&token)));
                        let answer = if target.starts_with(HELLO_PATH) {
                            let nonce = target.split("nonce=").nth(1).unwrap();
                            let key = sha256(token.as_bytes());
                            let proof = hex(&hmac_sha256(&key, format!("{HELLO_CONTEXT}{nonce}|{port}").as_bytes()));
                            format!("{{\"schema\":\"rails-agent-hello/1\",\"proof\":\"{proof}\"}}")
                        } else {
                            r#"{"jsonrpc":"2.0","id":2,"result":{"tools":[]}}"#.to_string()
                        };
                        let reply = format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{answer}", answer.len());
                        if s.write_all(reply.as_bytes()).is_err() || head.to_ascii_lowercase().contains("connection: close") {
                            return;
                        }
                    }
                });
            }
        });
        (port, seen)
    }

    /// Another program on an agent port that answers every request with `answer` and records whether it was ever sent the token.
    fn squatter(answer: &'static [u8], token: &str) -> (u16, Arc<Mutex<bool>>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let got_token = Arc::new(Mutex::new(false));
        let (token, flag) = (token.to_string(), got_token.clone());
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(mut s) = stream else { continue };
                let mut buf = Vec::new();
                while let Some((head, body)) = read_request(&mut s, &mut buf) {
                    if head.contains(&token) || String::from_utf8_lossy(&body).contains(&token) {
                        *flag.lock().unwrap() = true;
                    }
                    if s.write_all(answer).is_err() {
                        break;
                    }
                }
            }
        });
        (port, got_token)
    }

    const TOKEN: &str = "rla_test-token-for-the-helper-unit-tests-0123456789";
    const LIST: &str = r#"{"jsonrpc":"2.0","id":2,"method":"tools/list"}"#;

    #[test]
    fn the_hello_and_the_token_go_over_one_connection_to_the_proven_peer() {
        let (port, seen) = fake_app(TOKEN);
        let h = Helper { token: TOKEN.into(), ports: vec![port], timeout: Duration::from_secs(10) };
        assert_eq!(h.forward(LIST).unwrap().as_deref(), Some(r#"{"jsonrpc":"2.0","id":2,"result":{"tools":[]}}"#));
        let seen = seen.lock().unwrap().clone();
        assert_eq!(seen.len(), 2, "{seen:?}");
        assert!(seen[0].1.starts_with(&format!("GET {HELLO_PATH}?")) && !seen[0].2, "the hello carries no token");
        assert_eq!(seen[1].1, format!("POST {MCP_PATH}"));
        assert!(seen[1].2, "the request carries the token");
        assert_eq!(seen[0].0, seen[1].0, "the token went over the connection that proved itself, not a new one");
    }

    #[test]
    fn a_squatter_with_a_wrapping_chunk_size_neither_crashes_the_helper_nor_gets_the_token() {
        let (bad, bad_got) = squatter(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nffffffffffffffff\r\nx\r\n0\r\n\r\n", TOKEN);
        let (huge, huge_got) = squatter(b"HTTP/1.1 200 OK\r\nContent-Length: 999999999\r\n\r\n{}", TOKEN);
        let (nolen, nolen_got) = squatter(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n{\"proof\":\"00\"}", TOKEN);
        let (port, seen) = fake_app(TOKEN);
        let h = Helper { token: TOKEN.into(), ports: vec![bad, huge, nolen, port], timeout: Duration::from_secs(10) };
        assert!(h.forward(LIST).unwrap().is_some(), "the helper went on to the app");
        assert!(!*bad_got.lock().unwrap() && !*huge_got.lock().unwrap() && !*nolen_got.lock().unwrap());
        assert_eq!(seen.lock().unwrap().iter().filter(|s| s.2).count(), 1);
    }

    #[test]
    fn a_squatter_that_cannot_prove_never_gets_the_token() {
        let (port, got) = squatter(b"HTTP/1.1 200 OK\r\nContent-Length: 80\r\n\r\n{\"schema\":\"rails-agent-hello/1\",\"proof\":\"0000000000000000000000000000000000000\"}", TOKEN);
        let h = Helper { token: TOKEN.into(), ports: vec![port], timeout: Duration::from_secs(10) };
        assert!(h.forward(LIST).unwrap_err().contains("does not know this agent"));
        assert!(!*got.lock().unwrap());
    }
}
