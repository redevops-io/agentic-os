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
//   import_manifest {path}          -> {"ok", "imported": {...}, + status}
// Errors: {"ok": false, "error": code, "words": "..."}. An older sidecar without the command answers nothing usable: the page
// is told `unsupported` and hides the section.

use serde_json::{json, Map, Value};

pub const OPS: &[&str] = &["status", "link", "unlink", "connect", "disconnect", "check", "import_manifest"];
/// The most fields an app's connect form has, and their bounds.
pub const MAX_FIELDS: usize = 16;
pub const MAX_FIELD_VALUE: usize = 4096;
pub const MAX_LABEL: usize = 120;
pub const MAX_PATH: usize = 1024;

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
        out.insert(name.clone(), Value::String(v.trim().to_string()));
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
            let p = str_arg(args, "path").trim();
            if p.is_empty() || p.len() > MAX_PATH || p.chars().any(char::is_control) || !std::path::Path::new(p).is_absolute() {
                return Err("Give the full path of the suite's connection manifest.".to_string());
            }
            obj.insert("path".to_string(), Value::String(p.to_string()));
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
        assert!(request("import_manifest", &json!({"path": "relative/manifest.json"})).is_err());
        assert!(request("import_manifest", &json!({"path": ""})).is_err());
        let abs = if cfg!(windows) { "C:\\suite\\connection-manifest.json" } else { "/srv/suite/connection-manifest.json" };
        assert_eq!(request("import_manifest", &json!({"path": abs})).unwrap()["path"], abs);
        for bad in ["model", "delete_everything", ""] {
            assert!(request(bad, &json!({})).is_err(), "{bad}");
        }
    }

    #[test]
    fn connect_fields_are_bounded_and_a_bad_value_is_never_echoed() {
        let r = request("connect", &json!({"provider": "twenty", "fields": {"base_url": "http://127.0.0.1:3000", "api_key": " tk-0001 "}})).unwrap();
        assert_eq!(r["fields"], json!({"base_url": "http://127.0.0.1:3000", "api_key": "tk-0001"}));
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
