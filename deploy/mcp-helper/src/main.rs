//! rails-mcp: the rAIls Apps MCP helper. A standard MCP server on stdio (newline-delimited JSON-RPC 2.0) that forwards every message
//! to the app's MCP Streamable-HTTP endpoint on loopback. It is what Claude Desktop, and any client that starts local MCP servers,
//! runs to reach the Mac App Store app: it ships inside the app (Contents/MacOS/rails-mcp), runs in its OWN App Sandbox (network
//! client only: it reads no file, and it does not rely on a sandboxed parent), and needs no Node.js or other runtime.
//!
//! It adds no authority and keeps no state:
//!   * the token comes from the environment (RAILS_TOKEN, put in the client's settings when the person connected the agent in the
//!     app); it is never printed or logged;
//!   * the app listens for agents on a stable loopback port (the first free of 47615, 47616, 47617: agentic_os/local_agents.py
//!     AGENT_PORTS). Before the token is sent anywhere, the port must prove it is the app that issued it:
//!     GET /api/agent-gateway/hello?kid=<first 16 hex of sha256(token)>&nonce=<random> is answered with
//!     HMAC-SHA256(key = sha256(token), "rails-agent-hello/1|<nonce>|<port>"). Another process on the port cannot answer, and
//!     relaying the question to the app's real port gives a proof for the wrong port;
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
    std::fs::File::open("/dev/urandom").and_then(|mut f| f.read_exact(&mut buf)).ok()?;
    Some(hex(&buf))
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

fn dechunk(mut raw: &[u8]) -> Option<Vec<u8>> {
    let mut out = Vec::new();
    loop {
        let line_end = raw.windows(2).position(|w| w == b"\r\n")?;
        let size_text = std::str::from_utf8(&raw[..line_end]).ok()?;
        let size = usize::from_str_radix(size_text.split(';').next()?.trim(), 16).ok()?;
        raw = &raw[line_end + 2..];
        if size == 0 {
            return Some(out);
        }
        if raw.len() < size + 2 {
            return None;
        }
        out.extend_from_slice(&raw[..size]);
        raw = &raw[size + 2..];
    }
}

fn request(port: u16, method: &str, path: &str, headers: &[(&str, &str)], body: &[u8], timeout: Duration) -> Result<Reply, HttpError> {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let mut s = TcpStream::connect_timeout(&addr, Duration::from_secs(3)).map_err(|_| HttpError::Unreachable)?;
    let _ = s.set_read_timeout(Some(timeout));
    let _ = s.set_write_timeout(Some(Duration::from_secs(30)));
    let mut head = format!("{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUser-Agent: rails-mcp/{VERSION}\r\nConnection: close\r\n");
    for (k, v) in headers {
        head.push_str(&format!("{k}: {v}\r\n"));
    }
    if method == "POST" {
        head.push_str(&format!("Content-Length: {}\r\n", body.len()));
    }
    head.push_str("\r\n");
    let mut out = head.into_bytes();
    out.extend_from_slice(body);
    s.write_all(&out).map_err(|e| HttpError::Broken(e.kind().to_string()))?;
    let mut raw = Vec::new();
    let mut chunk = [0u8; 16384];
    loop {
        match s.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => {
                raw.extend_from_slice(&chunk[..n]);
                if raw.len() > MAX_RESPONSE {
                    return Err(HttpError::Broken("the answer was too large".into()));
                }
            }
            Err(e) => return Err(HttpError::Broken(e.kind().to_string())),
        }
    }
    let split = raw.windows(4).position(|w| w == b"\r\n\r\n").ok_or_else(|| HttpError::Broken("not an HTTP answer".into()))?;
    let head = String::from_utf8_lossy(&raw[..split]).to_string();
    let status = head.split_whitespace().nth(1).and_then(|c| c.parse::<u16>().ok()).ok_or_else(|| HttpError::Broken("no status".into()))?;
    let chunked = head.lines().any(|l| {
        let l = l.to_ascii_lowercase();
        l.starts_with("transfer-encoding:") && l.contains("chunked")
    });
    let rest = &raw[split + 4..];
    let body = if chunked { dechunk(rest).ok_or_else(|| HttpError::Broken("a broken chunked answer".into()))? } else { rest.to_vec() };
    Ok(Reply { status, body })
}

// ── finding the app, and forwarding ─────────────────────────────────────────────────────────────────────────────────────

struct Helper {
    token: String,
    ports: Vec<u16>,
    timeout: Duration,
}

impl Helper {
    /// The port of the app that issued this token, proven before the token is sent.
    fn find_app(&self) -> Result<u16, String> {
        let key = sha256(self.token.as_bytes());
        let kid = &hex(&key)[..16];
        let mut answered = false;
        for &port in &self.ports {
            let Some(n) = nonce() else { return Err("no random numbers are available on this Mac".into()) };
            let path = format!("{HELLO_PATH}?kid={kid}&nonce={n}");
            match request(port, "GET", &path, &[("Accept", "application/json")], b"", Duration::from_secs(5)) {
                Err(HttpError::Unreachable) => continue,
                Err(HttpError::Broken(_)) => {
                    answered = true;
                    continue;
                }
                Ok(r) => {
                    answered = true;
                    if r.status != 200 {
                        continue;
                    }
                    let text = String::from_utf8_lossy(&r.body).to_string();
                    let got = top_level(&text, "proof").unwrap_or_default();
                    let want = format!("\"{}\"", hex(&hmac_sha256(&key, format!("{HELLO_CONTEXT}{n}|{port}").as_bytes())));
                    if ct_eq(got.as_bytes(), want.as_bytes()) {
                        return Ok(port);
                    }
                    log(&format!("port {port} answered but could not prove it is the rAIls app that issued this token; nothing was sent to it"));
                }
            }
        }
        Err(if answered {
            "the rAIls Apps app on this Mac does not know this agent: it was disconnected, or its permissions ended. Connect it again in \
             the app (Agents, Connect) and put the new settings in this client"
                .into()
        } else {
            "the rAIls Apps app is not running on this Mac: open it, then try again".into()
        })
    }

    fn forward(&self, line: &str) -> Result<Option<String>, String> {
        let port = self.find_app()?;
        let auth = format!("Bearer {}", self.token);
        let headers = [("Authorization", auth.as_str()), ("Content-Type", "application/json"), ("Accept", "application/json, text/event-stream")];
        match request(port, "POST", MCP_PATH, &headers, line.as_bytes(), self.timeout) {
            Ok(r) if r.status == 202 => Ok(None),
            Ok(r) if r.status == 200 => {
                let text = String::from_utf8_lossy(&r.body).replace(['\r', '\n'], "");
                Ok(Some(text))
            }
            Ok(r) if r.status == 401 || r.status == 403 => Err("the rAIls Apps app refused this agent: it was disconnected, or its \
                permissions ended. Connect it again in the app (Agents, Connect)"
                .into()),
            Ok(r) => Err(format!("the rAIls Apps app answered HTTP {}", r.status)),
            Err(HttpError::Unreachable) => Err("the rAIls Apps app stopped: open it, then try again".into()),
            Err(HttpError::Broken(why)) => Err(format!("the connection to the rAIls Apps app failed ({why})")),
        }
    }
}

fn local_initialize(id: &str, line: &str) -> String {
    let asked = top_level(line, "params").and_then(|p| top_level(&p, "protocolVersion")).unwrap_or_default();
    let version = PROTOCOLS.iter().find(|v| asked == format!("\"{v}\"")).unwrap_or(&PROTOCOLS[1]);
    format!(
        "{{\"jsonrpc\":\"2.0\",\"id\":{id},\"result\":{{\"protocolVersion\":\"{version}\",\"capabilities\":{{\"tools\":{{\"listChanged\":false}}}},\
         \"serverInfo\":{{\"name\":\"rails-mcp\",\"version\":\"{VERSION}\"}},\"instructions\":{}}}}}",
        json_string("The rAIls Apps app is not reachable right now. Open it on this Mac; its tools then appear here.")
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

fn main() {
    let token = std::env::var("RAILS_TOKEN").unwrap_or_default().trim().to_string();
    let timeout_ms = std::env::var("RAILS_TIMEOUT_MS").ok().and_then(|v| v.parse::<u64>().ok()).unwrap_or(120_000).clamp(1_000, 600_000);
    let helper = Helper { token, ports: ports_from_env(), timeout: Duration::from_millis(timeout_ms) };
    let token_problem = if helper.token.is_empty() {
        Some("RAILS_TOKEN is not set: connect this agent in the rAIls Apps app (Agents, Connect) and paste the settings it shows")
    } else if !helper.token.starts_with(TOKEN_PREFIX) || helper.token.len() > 200 || helper.token.chars().any(|c| !c.is_ascii_graphic()) {
        Some("RAILS_TOKEN is not a token the rAIls Apps app issued: connect this agent again in the app and paste the settings it shows")
    } else {
        None
    };
    if let Some(p) = token_problem {
        log(p);
    }
    let stdin = io::stdin();
    let mut stdout = io::stdout();
    for line in stdin.lock().lines() {
        let Ok(line) = line else { break };
        let line = line.trim();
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

    #[test]
    fn chunked_answers_are_decoded() {
        assert_eq!(dechunk(b"4\r\nWiki\r\n5;x=y\r\npedia\r\n0\r\n\r\n").unwrap(), b"Wikipedia");
        assert!(dechunk(b"ff\r\nshort").is_none());
    }
}
