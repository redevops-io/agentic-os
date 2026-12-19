// The Apps view's connections section, in every build: the business apps a person connects, the linked suite services and
// the suite manifest, all through the sidecar's `config` command (agentic_os/installation_config.py, the per-installation
// configuration `aos.installation-config/v1`).
//
// Exactly like the Model view (src/model_config.rs): each action runs `redevops-sidecar config` with ONE JSON request on its
// stdin (the op and its checked arguments, plus the credential store's master key and where it is kept), and the one-line JSON
// answer goes to the page. Nothing travels on the command line. An app's key typed here is sent once, checked with the app by
// the sidecar and kept only if the app accepted it; answers never contain it.
//
// The ops (sidecar contract):
//   status                          -> {"ok", "schema", "credentials", "models", "connections", "linked_services", "suite_env"}
//   link {id, label?, url}          -> status          unlink {id} -> status
//   connect {provider, fields}      -> {"ok", "outcome": {...}, + status}       disconnect {provider} / check {provider} likewise
//   import_manifest {manifest, keys?} -> {"ok", "imported": {...}, + status}    (the TEXTS of connection-manifest.json and
//                                      keys.env the person chose in the system's file chooser; never a path, so it works in the
//                                      Store build's sandbox, and the sidecar opens no path from that manifest for keys)
//   suite_env_forget {drop_paths?}  -> {"ok", "forgotten": {forgotten, removed, pending, dropped_pending, not_dropped, words},
//                                      + status} (stops writing the suite's model.env and deletes the copies it can reach; with
//                                      drop_paths, the copies out of reach that the page SHOWED the person and the person confirmed
//                                      twice, it also stops tracking those, and only those: they may still hold a key)
// Errors: {"ok": false, "error": code, "words": "..."}. An older sidecar without the command answers nothing usable: the page
// is told `unsupported` and hides the section.

use serde_json::{json, Map, Value};

pub const OPS: &[&str] = &["status", "link", "unlink", "connect", "disconnect", "check", "import_manifest", "suite_env_forget"];
/// The most fields an app's connect form has, and their bounds.
pub const MAX_FIELDS: usize = 16;
pub const MAX_FIELD_VALUE: usize = 4096;
pub const MAX_LABEL: usize = 120;
/// The largest chosen manifest and keys file the import takes. A manifest `./suite.sh up` writes is a few KiB, its keys file
/// well under one. With JSON escaping, both fit the sidecar's one request line (256 KiB, agentic_os/desktop_config_cli.py).
pub const MAX_MANIFEST_TEXT: usize = 96 * 1024;
pub const MAX_KEYS_TEXT: usize = 16 * 1024;
/// The most copies one "stop tracking" names (the sidecar keeps at most 16 copies of model.env), and the longest path.
pub const MAX_DROP_PATHS: usize = 16;
pub const MAX_DROP_PATH: usize = 4096;

/// `drop_paths`: the copies the page showed, as absolute paths (POSIX `/...`, a Windows drive `C:\...` / `C:/...`, or UNC
/// `\\server\...`), 1 to MAX_DROP_PATHS of them, no control character. None when absent; an error for anything else.
fn drop_paths(args: &Value) -> Result<Option<Vec<Value>>, String> {
    let Some(v) = args.get("drop_paths") else { return Ok(None) };
    let bad = || "The copies to stop tracking are not a list of absolute paths, so nothing was sent.".to_string();
    let list = v.as_array().ok_or_else(bad)?;
    if list.is_empty() || list.len() > MAX_DROP_PATHS {
        return Err(bad());
    }
    let mut out = Vec::new();
    for p in list {
        let p = p.as_str().ok_or_else(bad)?;
        let b = p.as_bytes();
        let absolute = p.starts_with('/')
            || p.starts_with("\\\\")
            || (b.len() >= 3 && b[0].is_ascii_alphabetic() && b[1] == b':' && (b[2] == b'\\' || b[2] == b'/'));
        if !absolute || p.len() > MAX_DROP_PATH || p.chars().any(char::is_control) {
            return Err(bad());
        }
        out.push(Value::String(p.to_string()));
    }
    Ok(Some(out))
}

/// A chosen file's text: bounded, and no control character but line breaks and tabs. The words never echo the content.
fn file_text(args: &Value, name: &str, max: usize, what: &str) -> Result<Option<String>, String> {
    match args.get(name) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(t)) if t.len() <= max && !t.chars().any(|c| c.is_control() && !matches!(c, '\n' | '\r' | '\t')) => {
            Ok(Some(t.clone()))
        }
        Some(_) => Err(format!("The {what} you chose is not a text file of the expected size, so it was not sent.")),
    }
}

/// A connect field that is an address (its name says url or address) goes through the same rules as a linked address
/// (linked_apps::parse: no plain http to a public address, no user name, query or fragment).
fn is_address_field(name: &str) -> bool {
    name.contains("url") || name.contains("address")
}

fn word_ok(s: &str, first_digit_ok: bool, extra: &[u8], max: usize) -> bool {
    let b = s.as_bytes();
    !b.is_empty()
        && b.len() <= max
        && (b[0].is_ascii_lowercase() || (first_digit_ok && b[0].is_ascii_digit()))
        && b.iter().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || extra.contains(c))
}

/// An app's provider name (agentic_os/app_connections.py `_PROVIDER`): `^[a-z][a-z0-9_]{0,63}$`.
pub fn provider_ok(p: &str) -> bool {
    word_ok(p, false, b"_", 64)
}

/// A linked service id: `^[a-z0-9][a-z0-9_-]{0,62}$`.
pub fn service_id_ok(id: &str) -> bool {
    word_ok(id, true, b"_-", 63)
}

fn str_arg<'a>(args: &'a Value, name: &str) -> &'a str {
    args.get(name).and_then(Value::as_str).unwrap_or("")
}

fn provider(args: &Value) -> Result<String, String> {
    let p = str_arg(args, "provider").trim();
    if provider_ok(p) {
        Ok(p.to_string())
    } else {
        Err("Not an app of this list.".to_string())
    }
}

fn service_id(args: &Value) -> Result<String, String> {
    let id = str_arg(args, "id").trim();
    if service_id_ok(id) {
        Ok(id.to_string())
    } else {
        Err("Not a service of this list.".to_string())
    }
}

fn fields(args: &Value) -> Result<Map<String, Value>, String> {
    let given = args.get("fields").and_then(Value::as_object).ok_or_else(|| "Fill in the app's fields.".to_string())?;
    if given.is_empty() || given.len() > MAX_FIELDS {
        return Err("Fill in the app's fields.".to_string());
    }
    let mut out = Map::new();
    for (name, value) in given {
        if !provider_ok(name) {
            return Err("Unknown field.".to_string());
        }
        let v = value.as_str().ok_or_else(|| "A field must be text.".to_string())?;
        // never echo the value: it may be a key
        if v.len() > MAX_FIELD_VALUE || v.chars().any(char::is_control) {
            return Err("A field has line breaks or control characters, or is too long.".to_string());
        }
        let v = v.trim();
        if is_address_field(name) && !v.is_empty() {
            let parsed = crate::linked_apps::parse(v).map_err(|e| format!("{name}: {e}"))?;
            out.insert(name.clone(), Value::String(parsed.url()));
        } else {
            out.insert(name.clone(), Value::String(v.to_string()));
        }
    }
    Ok(out)
}

/// The request for `op` with its checked arguments (the store key is added by `model_config::request_line`).
pub fn request(op: &str, args: &Value) -> Result<Map<String, Value>, String> {
    if !OPS.contains(&op) {
        return Err("Not a configuration action.".to_string());
    }
    let mut obj = Map::new();
    obj.insert("op".to_string(), Value::String(op.to_string()));
    match op {
        "status" => {}
        "link" => {
            obj.insert("id".to_string(), Value::String(service_id(args)?));
            let url = crate::linked_apps::parse(str_arg(args, "url")).map_err(str::to_string)?;
            obj.insert("url".to_string(), Value::String(url.url()));
            let label = str_arg(args, "label").trim();
            if !label.is_empty() {
                if label.chars().count() > MAX_LABEL || label.chars().any(char::is_control) {
                    return Err("That name is not usable.".to_string());
                }
                obj.insert("label".to_string(), Value::String(label.to_string()));
            }
        }
        "unlink" => {
            obj.insert("id".to_string(), Value::String(service_id(args)?));
        }
        "connect" => {
            obj.insert("provider".to_string(), Value::String(provider(args)?));
            obj.insert("fields".to_string(), Value::Object(fields(args)?));
        }
        "disconnect" | "check" => {
            obj.insert("provider".to_string(), Value::String(provider(args)?));
        }
        "import_manifest" => {
            // the chosen files' contents only; a path from the page is never sent
            let manifest = file_text(args, "manifest", MAX_MANIFEST_TEXT, "manifest")?
                .filter(|t| !t.trim().is_empty())
                .ok_or_else(|| "Choose the suite's connection-manifest.json (and its keys.env with it).".to_string())?;
            obj.insert("manifest".to_string(), Value::String(manifest));
            if let Some(keys) = file_text(args, "keys", MAX_KEYS_TEXT, "keys file")? {
                obj.insert("keys".to_string(), Value::String(keys));
            }
        }
        "suite_env_forget" => {
            // only the paths the person was shown are ever dropped (review of #1200, D-1); `drop_pending` is not forwarded
            if let Some(paths) = drop_paths(args)? {
                obj.insert("drop_paths".to_string(), Value::Array(paths));
            }
        }
        _ => return Err("Not a configuration action.".to_string()),
    }
    Ok(obj)
}

/// What the page gets from the `config` command: its answer, or `unsupported` when the sidecar has no such command (an
/// older one prints its usage instead of a JSON object).
pub fn answer(stdout: &str, key_problem: Option<&str>) -> String {
    match crate::model_config::answer(stdout, key_problem) {
        Ok(a) => a,
        Err(_) => json!({
            "ok": false,
            "error": "unsupported",
            "words": "This version of the app's service cannot change connections from this window. Use Apps in the browser.",
        })
        .to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn names_are_checked() {
        for ok in ["twenty", "erpnext", "whatsapp_business", "a"] {
            assert!(provider_ok(ok), "{ok}");
        }
        for bad in ["", "Twenty", "1app", "a-b", "a/b", "../x", &"a".repeat(65)] {
            assert!(!provider_ok(bad), "{bad}");
        }
        for ok in ["console", "suite-revenue", "0crm", "a_b"] {
            assert!(service_id_ok(ok), "{ok}");
        }
        for bad in ["", "-x", "A", "a b", "a.b", &"a".repeat(64)] {
            assert!(!service_id_ok(bad), "{bad}");
        }
    }

    #[test]
    fn every_op_builds_a_checked_request_and_unknown_ops_are_refused() {
        assert_eq!(Value::Object(request("status", &json!({})).unwrap()), json!({"op": "status"}));
        let r = request("link", &json!({"id": "crm", "label": " Twenty CRM ", "url": "http://127.0.0.1:3000/"})).unwrap();
        assert_eq!(Value::Object(r), json!({"op": "link", "id": "crm", "label": "Twenty CRM", "url": "http://127.0.0.1:3000"}));
        assert!(request("link", &json!({"id": "crm", "url": "http://198.51.100.7:3000"})).is_err(), "plain http to a public address");
        assert!(request("link", &json!({"id": "crm", "url": "https://u:p@crm.example.invalid"})).is_err());
        assert!(request("link", &json!({"id": "crm", "label": "a\nb", "url": "http://127.0.0.1:3000"})).is_err());
        assert_eq!(Value::Object(request("unlink", &json!({"id": "crm"})).unwrap()), json!({"op": "unlink", "id": "crm"}));
        assert!(request("unlink", &json!({"id": "../x"})).is_err());
        for op in ["disconnect", "check"] {
            assert_eq!(Value::Object(request(op, &json!({"provider": "twenty"})).unwrap()), json!({"op": op, "provider": "twenty"}));
            assert!(request(op, &json!({"provider": "Twenty"})).is_err());
        }
        // the import sends the chosen files' texts, never a path (integrator decision on #1187, review N-1 of #1191)
        let r = request("import_manifest", &json!({"path": "/etc/passwd", "manifest": "{\"schema\": \"aos.suite-manifest/v1\"}\n",
                                                    "keys": "A_KEY=v\r\n"})).unwrap();
        assert_eq!(Value::Object(r), json!({"op": "import_manifest", "manifest": "{\"schema\": \"aos.suite-manifest/v1\"}\n", "keys": "A_KEY=v\r\n"}));
        let r = request("import_manifest", &json!({"manifest": "{}", "keys": null})).unwrap();
        assert_eq!(Value::Object(r), json!({"op": "import_manifest", "manifest": "{}"}));
        for bad in [json!({}), json!({"path": "/etc/passwd"}), json!({"manifest": "  \n"}), json!({"manifest": 7})] {
            assert!(request("import_manifest", &bad).is_err(), "{bad}");
        }
        let secret = "SECRET_VALUE_9";
        for bad in [
            json!({"manifest": format!("{{}}\u{0}{secret}")}),
            json!({"manifest": "x".repeat(MAX_MANIFEST_TEXT + 1)}),
            json!({"manifest": "{}", "keys": format!("K={secret}\u{1b}")}),
            json!({"manifest": "{}", "keys": "K=".to_string() + &"v".repeat(MAX_KEYS_TEXT)}),
        ] {
            let e = request("import_manifest", &bad).unwrap_err();
            assert!(!e.contains(secret) && e.contains("not sent"), "{e}");
        }
        for bad in ["model", "delete_everything", ""] {
            assert!(request(bad, &json!({})).is_err(), "{bad}");
        }
    }

    #[test]
    fn forget_sends_only_the_paths_shown_and_never_drop_pending() {
        assert_eq!(Value::Object(request("suite_env_forget", &json!({})).unwrap()), json!({"op": "suite_env_forget"}));
        for v in [json!(true), json!("true"), json!(1)] {
            assert_eq!(
                Value::Object(request("suite_env_forget", &json!({"drop_pending": v, "path": "/etc", "delete": false})).unwrap()),
                json!({"op": "suite_env_forget"}),
                "drop_pending alone drops nothing unseen: {v}"
            );
        }
        let shown = json!(["/Volumes/Gone/suite/model.env", "C:\\Users\\me\\suite\\model.env", "D:/suite/model.env", "\\\\nas\\s\\model.env"]);
        assert_eq!(
            Value::Object(request("suite_env_forget", &json!({"drop_paths": shown, "drop_pending": true})).unwrap()),
            json!({"op": "suite_env_forget", "drop_paths": shown})
        );
        let many: Vec<String> = (0..=MAX_DROP_PATHS).map(|i| format!("/p{i}/model.env")).collect();
        for bad in [
            json!([]),
            json!("/a/model.env"),
            json!(["relative/model.env"]),
            json!(["C:model.env"]),
            json!(["/a\nb/model.env"]),
            json!([1]),
            json!(many),
            json!([format!("/{}", "a".repeat(MAX_DROP_PATH))]),
        ] {
            assert!(request("suite_env_forget", &json!({"drop_paths": bad})).is_err(), "{bad}");
        }
    }

    #[test]
    fn connect_fields_are_bounded_and_a_bad_value_is_never_echoed() {
        let r = request("connect", &json!({"provider": "twenty", "fields": {"base_url": "http://127.0.0.1:3000/", "api_key": " tk-0001 "}})).unwrap();
        assert_eq!(r["fields"], json!({"base_url": "http://127.0.0.1:3000", "api_key": "tk-0001"}));
        // an address field follows the linked-address rules: no plain http to a public address, no user name in it
        for bad in ["http://198.51.100.7:3000", "https://u:p@crm.example.invalid", "ftp://crm.example.invalid"] {
            let e = request("connect", &json!({"provider": "twenty", "fields": {"base_url": bad, "api_key": "tk-0001"}})).unwrap_err();
            assert!(e.starts_with("base_url:") && !e.contains("tk-0001"), "{bad}: {e}");
        }
        assert!(request("connect", &json!({"provider": "erpnext", "fields": {"server_address": "http://203.0.113.9"}})).is_err());
        assert!(request("connect", &json!({"provider": "erpnext", "fields": {"server_address": "https://erp.example.invalid"}})).is_ok());
        for bad in [
            json!({"provider": "twenty"}),
            json!({"provider": "twenty", "fields": {}}),
            json!({"provider": "twenty", "fields": {"Api-Key": "x"}}),
            json!({"provider": "twenty", "fields": {"api_key": 5}}),
        ] {
            assert!(request("connect", &bad).is_err(), "{bad}");
        }
        let secret = "tk-secret\nwith-break";
        let e = request("connect", &json!({"provider": "twenty", "fields": {"api_key": secret}})).unwrap_err();
        assert!(!e.contains("tk-secret"));
        let long = "x".repeat(MAX_FIELD_VALUE + 1);
        assert!(request("connect", &json!({"provider": "twenty", "fields": {"api_key": long}})).is_err());
        let many: Map<String, Value> = (0..=MAX_FIELDS).map(|i| (format!("f{i}"), json!("v"))).collect();
        assert!(request("connect", &json!({"provider": "twenty", "fields": many})).is_err());
    }

    #[test]
    fn an_older_sidecar_is_reported_as_unsupported() {
        let a: Value = serde_json::from_str(&answer("usage: redevops-sidecar serve ...", None)).unwrap();
        assert_eq!(a["ok"], false);
        assert_eq!(a["error"], "unsupported");
        let a: Value = serde_json::from_str(&answer("{\"ok\":true,\"connections\":[]}", Some("locked"))).unwrap();
        assert_eq!(a["ok"], true);
        assert_eq!(a["keychain_problem"], "locked");
    }
}
