// The Model view, in every build: the model that answers Sidekick (and, by role, the apps and the mission planner).
//
// An app started from Finder, the Start menu or a desktop launcher has no shell environment, so "name the environment
// variable that holds the key" cannot work there. This view lets the person pick a model server running on this computer
// (found on loopback by its /v1/models answer, no key) or give the address, model name and API key of any OpenAI-compatible
// server elsewhere, and list the models that server offers.
//
// The launcher keeps none of it. Every action runs the sidecar's `model` command (agentic_os/desktop_model_cli.py) with ONE JSON
// request on its stdin: the person's input, checked here first, plus the credential store's master key and where it is kept
// (src/credentials_key.rs: Keychain, Credential Manager, Secret Service or the key file). Nothing goes on the command line. The sidecar applies the same rules as the browser's "Where
// your words may go" screen (agentic_os/model_egress.py) and keeps the API key in the app's encrypted credential store; what
// comes back says only whether a key is kept ("key_stored"), never the key. The page gets that JSON and nothing else.
//
// The checks here are the launcher's own address rules (src/linked_apps.rs `parse`: plain http only to this Mac and private
// networks, no user name, query or fragment), so a key is never even handed to the sidecar for a cleartext public address.

use serde_json::{json, Map, Value};

/// The kinds of content a model may receive (agentic_os/model_egress.py CATEGORIES).
pub const CATEGORIES: &[&str] = &["question", "context", "knowledge", "app_state"];
/// Longest model name and key accepted.
pub const MAX_MODEL: usize = 200;
pub const MAX_KEY: usize = 4096;
/// Who uses an endpoint (agentic_os/model_egress.py ROLES): Sidekick, the governed apps and suite services, the mission planner.
pub const ROLES: &[&str] = &["sidekick", "apps", "planner"];

fn roles_ok(roles: Option<&[String]>) -> Result<Option<Vec<String>>, String> {
    let Some(roles) = roles else { return Ok(None) };
    let mut out: Vec<String> = Vec::new();
    for r in roles {
        if !ROLES.contains(&r.as_str()) {
            return Err("Unknown use of a model.".to_string());
        }
        if !out.contains(r) {
            out.push(r.clone());
        }
    }
    Ok(Some(out))
}

fn with_roles(mut obj: Map<String, Value>, roles: Option<&[String]>) -> Result<Map<String, Value>, String> {
    if let Some(r) = roles_ok(roles)? {
        obj.insert("roles".to_string(), json!(r));
    }
    Ok(obj)
}

fn categories_ok(cats: &[String]) -> Result<Vec<String>, String> {
    if cats.is_empty() {
        return Err("Tick at least one kind of content the model may receive.".to_string());
    }
    let mut out: Vec<String> = Vec::new();
    for c in cats {
        if !CATEGORIES.contains(&c.as_str()) {
            return Err("Unknown kind of content.".to_string());
        }
        if !out.contains(c) {
            out.push(c.clone());
        }
    }
    Ok(out)
}

fn model_ok(model: &str, required: bool) -> Result<String, String> {
    let m = model.trim();
    if m.is_empty() {
        return if required { Err("Give the model's name, as the server lists it.".to_string()) } else { Ok(String::new()) };
    }
    if m.chars().count() > MAX_MODEL || m.chars().any(|c| c.is_control()) {
        return Err("That model name is not usable.".to_string());
    }
    Ok(m.to_string())
}

fn key_ok(key: &str) -> Result<String, String> {
    let k = key.trim();
    if k.len() > MAX_KEY || k.chars().any(|c| c.is_whitespace() || c.is_control()) {
        return Err("That does not look like a key: it has spaces, line breaks or control characters, or is too long.".to_string());
    }
    Ok(k.to_string())
}

/// An endpoint id as the sidecar makes them: `me_` and 10 lower-case hex digits.
pub fn id_ok(id: &str) -> bool {
    id.len() == 13 && id.starts_with("me_") && id[3..].bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// Whether a host of `linked_apps::parse` is this Mac.
fn loopback(host: &str) -> bool {
    host == "localhost"
        || host.parse::<std::net::IpAddr>().map(|ip| ip.is_loopback()).unwrap_or(false)
}

/// The request for a model server on this Mac the person picked from the found list: loopback only, no key.
/// `save_anyway`: the person chose to keep the endpoint although the test Save runs first failed (the sidecar refuses it otherwise).
fn with_save_anyway(mut obj: Map<String, Value>, save_anyway: bool) -> Map<String, Value> {
    if save_anyway {
        obj.insert("save_anyway".to_string(), Value::Bool(true));
    }
    obj
}

pub fn use_local(
    url: &str,
    model: &str,
    categories: &[String],
    roles: Option<&[String]>,
    save_anyway: bool,
) -> Result<Map<String, Value>, String> {
    let addr = crate::linked_apps::parse(url).map_err(str::to_string)?;
    if !loopback(&addr.host) {
        return Err("Only a model server on this Mac can be picked here.".to_string());
    }
    let obj = json!({
        "op": "authorize",
        "url": addr.url(),
        "model": model_ok(model, true)?,
        "categories": categories_ok(categories)?,
    });
    with_roles(with_save_anyway(obj.as_object().cloned().unwrap_or_default(), save_anyway), roles)
}

/// The request for a server at an address. An empty key keeps the key already kept for the same address and model (so a person
/// can change what it may receive without typing the key again).
pub fn set_remote(
    url: &str,
    model: &str,
    key: &str,
    categories: &[String],
    allow_external: bool,
    roles: Option<&[String]>,
    save_anyway: bool,
) -> Result<Map<String, Value>, String> {
    let addr = crate::linked_apps::parse(url).map_err(str::to_string)?;
    let key = key_ok(key)?;
    let mut obj = json!({
        "op": "authorize",
        "url": addr.url(),
        "model": model_ok(model, true)?,
        "categories": categories_ok(categories)?,
        "allow_external": allow_external,
    })
    .as_object()
    .cloned()
    .unwrap_or_default();
    if key.is_empty() {
        obj.insert("keep_key".to_string(), Value::Bool(true));
    } else {
        obj.insert("key".to_string(), Value::String(key));
    }
    with_roles(with_save_anyway(obj, save_anyway), roles)
}

/// The request that lists the models an OpenAI-compatible server offers (`GET <address>/v1/models`): either at a typed address
/// (with a typed key, used for this one request and not kept) or at an allowed endpoint (`id`, with its kept key). An address outside
/// this computer's network is asked only with `allow_external` (the person's confirmation); the sidecar refuses it otherwise.
pub fn list_models(url: &str, key: &str, id: &str, allow_external: bool) -> Result<Map<String, Value>, String> {
    let mut obj = Map::new();
    obj.insert("op".to_string(), Value::String("models".to_string()));
    if !id.trim().is_empty() {
        if !id_ok(id.trim()) {
            return Err("Not a model address of this list.".to_string());
        }
        obj.insert("id".to_string(), Value::String(id.trim().to_string()));
        return Ok(obj);
    }
    let addr = crate::linked_apps::parse(url).map_err(str::to_string)?;
    obj.insert("url".to_string(), Value::String(addr.url()));
    if allow_external {
        obj.insert("allow_external".to_string(), Value::Bool(true));
    }
    let key = key_ok(key)?;
    if !key.is_empty() {
        obj.insert("key".to_string(), Value::String(key));
    }
    Ok(obj)
}

pub fn simple(op: &str) -> Map<String, Value> {
    json!({ "op": op }).as_object().cloned().unwrap_or_default()
}

pub fn with_id(op: &str, id: &str) -> Result<Map<String, Value>, String> {
    if !id_ok(id) {
        return Err("Not a model address of this list.".to_string());
    }
    Ok(json!({ "op": op, "id": id }).as_object().cloned().unwrap_or_default())
}

/// The one line the `model` (or `config`) command reads: the request, plus the credential store's key and where it is kept,
/// when the OS store gave one.
pub fn request_line(
    mut req: Map<String, Value>,
    key: Option<&(crate::credentials_key::MasterKey, crate::credentials_key::StoreKind)>,
) -> crate::credentials_key::SecretString {
    if let Some((k, kind)) = key {
        req.insert(crate::credentials_key::RECORD_KEY.to_string(), Value::String(k.encoded().to_string()));
        req.insert(crate::credentials_key::STORE_KEY.to_string(), Value::String(kind.as_str().to_string()));
    }
    let mut obj = Value::Object(req);
    let line = crate::credentials_key::SecretString::new(format!("{obj}\n"));
    // the request may also carry a key the person typed: zero every text of the map before it is dropped
    zero_values(&mut obj);
    line
}

/// The one line `bootstrap --key-record-on-stdin` ("Check this device") reads: the credential store's key and where it is kept when
/// the OS store gave it, else that store's problem in words (`keychain_problem`), so the report can say why a saved model key
/// cannot be read. Never an argument; the report prints neither the line nor the key.
pub fn report_line(
    key: &Result<(crate::credentials_key::MasterKey, crate::credentials_key::StoreKind), String>,
) -> crate::credentials_key::SecretString {
    match key {
        Ok((k, kind)) => k.record_line(*kind),
        Err(problem) => {
            let obj = json!({ "keychain_problem": problem });
            crate::credentials_key::SecretString::new(format!("{obj}\n"))
        }
    }
}

fn zero_values(v: &mut Value) {
    match v {
        Value::String(s) => crate::credentials_key::zero_string(s),
        Value::Array(a) => a.iter_mut().for_each(zero_values),
        Value::Object(o) => o.values_mut().for_each(zero_values),
        _ => {}
    }
}

/// The ops that save no credential, so a service started without the store's key misses nothing by them: they only look
/// (status, detect, the model list, a test of a saved model, a check of a connection) or keep a plain address (link, unlink).
/// Saving or removing a key (authorize, revoke, connect, disconnect, import_manifest) is refused until the service is restarted.
pub const LOOK_ONLY_OPS: &[&str] = &["status", "detect", "models", "test", "check", "link", "unlink"];

/// The words that refuse an action when the running service was started WITHOUT the credential store's key and the key can be
/// read now: what the action saved would be invisible to that service until it is started again. None: go ahead.
pub fn keyless_refusal(running_started_keyless: bool, key_now: bool, op: &str) -> Option<String> {
    if running_started_keyless && key_now && !LOOK_ONLY_OPS.contains(&op) {
        Some(format!(
            "The app's service started while {} could not be read, so it cannot use saved keys. Stop it and \
             Start it again (or quit and reopen the app), then try once more.",
            crate::credentials_key::STORE_NAME
        ))
    } else {
        None
    }
}

/// What the page gets: the sidecar's answer (one JSON object), with the key store's problem added when the key could not be read.
/// The page never sees the request line.
pub fn answer(stdout: &str, keychain_problem: Option<&str>) -> Result<String, String> {
    answer_saved(stdout, keychain_problem, None)
}

/// [`answer`], with `key_saved` beside the key store's problem: whether the app's credentials folder holds saved keys (main.rs
/// keys_saved). The Model view says "a key saved earlier is kept" only when it may (B8-01 W-C7, N-R3). Not added without a problem.
pub fn answer_saved(stdout: &str, keychain_problem: Option<&str>, key_saved: Option<bool>) -> Result<String, String> {
    let mut v: Value = serde_json::from_str(stdout.trim()).map_err(|_| "The app's service gave no usable answer.".to_string())?;
    let obj = v.as_object_mut().ok_or_else(|| "The app's service gave no usable answer.".to_string())?;
    if let Some(p) = keychain_problem {
        obj.insert("keychain_problem".to_string(), Value::String(p.to_string()));
        if let Some(saved) = key_saved {
            obj.insert("key_saved".to_string(), Value::Bool(saved));
        }
    }
    Ok(v.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cats(v: &[&str]) -> Vec<String> {
        v.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn a_local_pick_is_loopback_only_and_carries_no_key() {
        let r = use_local("http://127.0.0.1:11434", "llama3.2:latest", &cats(&["question", "knowledge", "question"]), None, false).unwrap();
        assert_eq!(r["url"], "http://127.0.0.1:11434");
        assert_eq!(r["categories"], json!(["question", "knowledge"]));
        assert!(!r.contains_key("key") && !r.contains_key("keep_key"));
        assert!(use_local("http://localhost:1234/", "m", &cats(&["question"]), None, false).is_ok());
        assert!(use_local("http://[::1]:1234", "m", &cats(&["question"]), None, false).is_ok());
        for bad in ["http://192.168.1.5:11434", "http://studio.local:1234", "https://models.example.invalid"] {
            assert!(use_local(bad, "m", &cats(&["question"]), None, false).is_err(), "{bad}");
        }
        assert!(use_local("http://127.0.0.1:11434", "", &cats(&["question"]), None, false).is_err());
        assert!(use_local("http://127.0.0.1:11434", "m", &[], None, false).is_err());
        assert!(use_local("http://127.0.0.1:11434", "m", &cats(&["everything"]), None, false).is_err());
    }

    #[test]
    fn a_remote_address_follows_the_launchers_url_rules_and_the_key_is_checked() {
        let r = set_remote("https://models.example.invalid/v1", "gpt-x", " sk-test-0001 ", &cats(&["question"]), true, None, false).unwrap();
        assert_eq!(r["url"], "https://models.example.invalid/v1");
        assert_eq!(r["key"], "sk-test-0001");
        assert_eq!(r["allow_external"], true);
        // plain http only to this Mac and private networks (security review of #1146, L-3)
        assert!(set_remote("http://198.51.100.7:8000", "m", "k", &cats(&["question"]), true, None, false).is_err());
        assert!(set_remote("http://192.168.1.20:8000", "m", "k", &cats(&["question"]), false, None, false).is_ok());
        for bad in ["https://user:pw@models.example.invalid", "https://models.example.invalid/?key=x", "ftp://x", "https://a b"] {
            assert!(set_remote(bad, "m", "k", &cats(&["question"]), true, None, false).is_err(), "{bad}");
        }
        for bad_key in ["zq9-has space", "zq9-line\nbreak", &"x".repeat(MAX_KEY + 1)] {
            let e = set_remote("https://models.example.invalid", "m", bad_key, &cats(&["question"]), true, None, false).unwrap_err();
            assert!(!e.contains(bad_key.trim()), "the error does not echo the key");
        }
        assert!(set_remote("https://models.example.invalid", "", "k", &cats(&["question"]), true, None, false).is_err(), "a remote model needs its name");
        let keep = set_remote("https://models.example.invalid", "m", "", &cats(&["question"]), true, None, false).unwrap();
        assert_eq!(keep["keep_key"], true);
        assert!(!keep.contains_key("key"));
    }

    #[test]
    fn a_service_started_without_the_key_is_restarted_before_anything_is_saved() {
        assert!(keyless_refusal(true, true, "authorize").unwrap().contains("Stop it and Start it again"));
        for op in ["connect", "disconnect", "revoke", "import_manifest"] {
            assert!(keyless_refusal(true, true, op).is_some(), "{op} saves or removes a key");
        }
        // review N6: listing, testing, checking and plain links save no key
        for op in ["status", "detect", "models", "test", "check", "link", "unlink"] {
            assert!(keyless_refusal(true, true, op).is_none(), "{op}");
        }
        assert!(keyless_refusal(false, true, "authorize").is_none(), "started with the key");
        assert!(keyless_refusal(true, false, "authorize").is_none(), "no key now either: the sidecar says so itself");
    }

    #[test]
    fn ids_are_checked_and_the_request_line_carries_the_store_key_only_inside_the_json() {
        assert!(id_ok("me_0123456789") && id_ok("me_abcdefabcd"));
        for bad in ["me_012345678", "me_0123456789a", "xx_0123456789", "me_ABCDEF0123", "me_../../etc", ""] {
            assert!(!id_ok(bad), "{bad}");
            assert!(with_id("test", bad).is_err());
        }
        let line = request_line(simple("status"), None);
        assert_eq!(&*line, "{\"op\":\"status\"}\n");
        let k = crate::credentials_key::obtain(&Fake::default(), &mut |b: &mut [u8]| {
            b.fill(9);
            Ok(())
        })
        .unwrap();
        let line = request_line(with_id("test", "me_0123456789").unwrap(), Some(&(k.clone(), crate::credentials_key::StoreKind::KeyFile)));
        assert!(line.ends_with('\n') && line.matches('\n').count() == 1);
        let v: Value = serde_json::from_str(line.trim_end()).unwrap();
        assert_eq!(v["op"], "test");
        assert_eq!(v["credentials_key"], &*k.encoded());
        assert_eq!(v["credentials_store"], "key-file");
    }

    #[test]
    fn the_device_reports_line_carries_the_store_key_or_the_keychain_problem_never_both() {
        let k = crate::credentials_key::obtain(&Fake::default(), &mut |b: &mut [u8]| {
            b.fill(7);
            Ok(())
        })
        .unwrap();
        let line = report_line(&Ok((k.clone(), crate::credentials_key::StoreKind::KeyFile)));
        assert!(line.ends_with('\n') && line.matches('\n').count() == 1);
        let v: Value = serde_json::from_str(line.trim_end()).unwrap();
        assert_eq!(v["credentials_key"], &*k.encoded());
        assert_eq!(v["credentials_store"], "key-file");
        assert!(v.get("keychain_problem").is_none());
        let line = report_line(&Err("The computer's keychain is locked.".to_string()));
        let v: Value = serde_json::from_str(line.trim_end()).unwrap();
        assert_eq!(v, json!({"keychain_problem": "The computer's keychain is locked."}));
    }

    #[test]
    fn the_page_gets_the_sidecars_answer_and_a_keychain_problem_in_words() {
        let a = answer("{\"ok\":true,\"endpoints\":[]}\n", None).unwrap();
        assert_eq!(serde_json::from_str::<Value>(&a).unwrap(), json!({"ok": true, "endpoints": []}));
        let a = answer("{\"ok\":true}", Some("The credential key could not be read (the Keychain is locked).")).unwrap();
        assert_eq!(serde_json::from_str::<Value>(&a).unwrap()["keychain_problem"], "The credential key could not be read (the Keychain is locked).");
        assert!(answer("not json", None).is_err() && answer("[1]", None).is_err());
        assert!(serde_json::from_str::<Value>(&a).unwrap().get("key_saved").is_none());
    }

    #[test]
    fn the_page_is_told_whether_saved_keys_exist_only_beside_a_keychain_problem() {
        let problem = Some("The credential key could not be read (the Keychain prompt was cancelled or denied).");
        for saved in [true, false] {
            let a: Value = serde_json::from_str(&answer_saved("{\"ok\":true}", problem, Some(saved)).unwrap()).unwrap();
            assert_eq!((a["keychain_problem"].as_str(), a["key_saved"].as_bool()), (problem, Some(saved)));
        }
        let a: Value = serde_json::from_str(&answer_saved("{\"ok\":true}", None, Some(false)).unwrap()).unwrap();
        assert_eq!(a, json!({"ok": true}));
    }

    #[test]
    fn roles_are_checked_and_passed_only_when_given() {
        let r = use_local("http://127.0.0.1:8080", "m", &cats(&["question"]), Some(&cats(&["apps", "sidekick", "apps"])), false).unwrap();
        assert_eq!(r["roles"], json!(["apps", "sidekick"]));
        assert!(!use_local("http://127.0.0.1:8080", "m", &cats(&["question"]), None, false).unwrap().contains_key("roles"));
        assert!(use_local("http://127.0.0.1:8080", "m", &cats(&["question"]), Some(&cats(&["admin"])), false).is_err());
        let r = set_remote("https://models.example.invalid", "m", "", &cats(&["app_state"]), true, Some(&cats(&["planner"])), false).unwrap();
        assert_eq!(r["roles"], json!(["planner"]));
        assert_eq!(set_remote("https://models.example.invalid", "m", "", &cats(&["app_state"]), true, Some(&[]), false).unwrap()["roles"], json!([]));
    }

    #[test]
    fn save_anyway_and_the_outside_confirmation_are_sent_only_when_the_person_chose_them() {
        let r = set_remote("https://models.example.invalid", "m", "", &cats(&["question"]), true, None, true).unwrap();
        assert_eq!(r["save_anyway"], true);
        assert!(!set_remote("https://models.example.invalid", "m", "", &cats(&["question"]), true, None, false).unwrap().contains_key("save_anyway"));
        assert_eq!(use_local("http://127.0.0.1:8080", "m", &cats(&["question"]), None, true).unwrap()["save_anyway"], true);
        assert!(!use_local("http://127.0.0.1:8080", "m", &cats(&["question"]), None, false).unwrap().contains_key("save_anyway"));
        assert_eq!(list_models("https://models.example.invalid", "", "", true).unwrap()["allow_external"], true);
        assert!(!list_models("https://models.example.invalid", "", "", false).unwrap().contains_key("allow_external"));
        assert!(!list_models("", "", "me_0123456789", true).unwrap().contains_key("allow_external"), "an allowed endpoint needs no new consent");
    }

    #[test]
    fn listing_models_takes_an_address_and_a_key_once_or_an_allowed_id() {
        let r = list_models("http://127.0.0.1:8000/", "", "", false).unwrap();
        assert_eq!(r["op"], "models");
        assert_eq!(r["url"], "http://127.0.0.1:8000");
        assert!(!r.contains_key("key"));
        let r = list_models("https://models.example.invalid", " sk-test-0002 ", "", false).unwrap();
        assert_eq!(r["key"], "sk-test-0002");
        let r = list_models("", "", "me_0123456789", false).unwrap();
        assert_eq!(r["id"], "me_0123456789");
        assert!(!r.contains_key("url"));
        assert!(list_models("", "", "me_nothex0000", false).is_err());
        assert!(list_models("http://198.51.100.7:8000", "k", "", false).is_err(), "no key over plain http to a public address");
        assert!(list_models("https://models.example.invalid", "has space", "", false).is_err());
    }

    #[derive(Default)]
    struct Fake(std::cell::RefCell<Option<Vec<u8>>>);
    impl crate::credentials_key::KeyItem for Fake {
        fn read(&self) -> Result<Option<crate::credentials_key::Secret>, String> {
            Ok(self.0.borrow().clone().map(crate::credentials_key::Secret::new))
        }
        fn create(&self, data: &[u8]) -> Result<bool, String> {
            *self.0.borrow_mut() = Some(data.to_vec());
            Ok(true)
        }
    }
}
