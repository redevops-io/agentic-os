// Folders the person lets the strict snap read, chosen through the desktop's file chooser (XDG Desktop Portal).
//
// Release finding SNAP-B2: the snap has no `home` plug, so its sidecar could not read ~/Documents or a USB drive, yet a typed folder was
// registered as healthy with 0 files. Owner decision 2026-12-23: keep strict confinement; user-selected folders come through the portals.
//
//   * "Choose folder…" (the Folders view, as in the Mac App Store build) calls org.freedesktop.portal.FileChooser.OpenFile with
//     `directory: true` on the session bus. The desktop shows its own file chooser, outside the snap; the person picks one or more folders.
//   * The document portal (xdg-document-portal) then exports each folder to this snap at /run/user/<uid>/doc/<id>/<name> and records the
//     permission in its own store, where it stays across restarts until the person removes it (their desktop's settings, or
//     `flatpak permission-remove`). A folder the snap can already read (removable media with `removable-media` connected) comes back as
//     itself. Org.freedesktop.portal.Documents.GetHostPaths tells where the folder is on disk, which is what the person types.
//   * The launcher keeps {id, path, host} per folder in `portal-folders.json` (0600) in its config directory, and at every start and after
//     every change writes the sidecar one record line on the tether pipe: {"folder_grants": [{"path": <portal path>, "host": <on disk>}]}
//     (agentic_os/desktop_folder_grants.py). The sidecar verifies every folder itself before it says anything is registered.
//
// Nothing here widens a permission: the launcher holds no access of its own (the portal grants it to the whole snap), runs no program and
// writes no environment variable. Outside a snap the app reads with the user's own permissions and the Folders view is not shown.

use dbus::arg::{PropMap, RefArg, Variant};
use dbus::blocking::LocalConnection;
use dbus::message::MatchRule;
use dbus::Path as DPath;
use serde::{Deserialize, Serialize};
use std::cell::RefCell;
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::rc::Rc;
use std::sync::{Mutex, MutexGuard};
use std::time::{Duration, Instant};

pub const STORE_FILE: &str = "portal-folders.json";
pub const MAX_FOLDERS: usize = 32;
pub const MAX_PATH: usize = 4096;

const PORTAL: &str = "org.freedesktop.portal.Desktop";
const PORTAL_PATH: &str = "/org/freedesktop/portal/desktop";
const IFACE_CHOOSER: &str = "org.freedesktop.portal.FileChooser";
const IFACE_REQUEST: &str = "org.freedesktop.portal.Request";
const DOCUMENTS: &str = "org.freedesktop.portal.Documents";
const DOCUMENTS_PATH: &str = "/org/freedesktop/portal/documents";
/// One D-Bus call (a portal that is being started by D-Bus activation needs a few seconds).
const CALL: Duration = Duration::from_secs(25);
/// How long the person may keep the file chooser open.
const CHOOSER_WAIT: Duration = Duration::from_secs(30 * 60);

/// Whether this build reads folders through the portal: a strict snap (snapd sets SNAP for the app's processes).
pub fn available() -> bool {
    std::env::var_os("SNAP").is_some_and(|s| !s.is_empty())
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Entry {
    /// 12 hex digits, random; the page refers to a folder by it.
    pub id: String,
    /// Where this app reads the folder (the document portal's path, or the folder itself).
    pub path: String,
    /// Where the folder is on disk (shown, and typed by the person).
    pub host: String,
}

fn id_ok(id: &str) -> bool {
    id.len() == 12 && id.bytes().all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
}

pub fn path_ok(path: &str) -> bool {
    !path.is_empty()
        && path.len() <= MAX_PATH
        && path.starts_with('/')
        && !path.trim_matches('/').is_empty()
        && !path.chars().any(|c| c.is_control())
        && !path.split('/').any(|p| p == "." || p == "..")
}

fn entry_ok(e: &Entry) -> bool {
    id_ok(&e.id) && path_ok(&e.path) && path_ok(&e.host)
}

pub fn load(dir: &Path) -> Vec<Entry> {
    let Ok(text) = std::fs::read_to_string(dir.join(STORE_FILE)) else { return Vec::new() };
    let Ok(v) = serde_json::from_str::<serde_json::Value>(&text) else { return Vec::new() };
    let mut out: Vec<Entry> = Vec::new();
    for item in v.get("folders").and_then(|f| f.as_array()).into_iter().flatten() {
        if let Ok(e) = serde_json::from_value::<Entry>(item.clone()) {
            if entry_ok(&e) && !out.iter().any(|o| o.id == e.id || o.path == e.path) && out.len() < MAX_FOLDERS {
                out.push(e);
            }
        }
    }
    out
}

pub fn save(dir: &Path, entries: &[Entry]) -> std::io::Result<()> {
    use std::os::unix::fs::PermissionsExt;
    std::fs::create_dir_all(dir)?;
    let text = serde_json::to_string_pretty(&serde_json::json!({ "v": 1, "folders": entries })).map_err(std::io::Error::other)?;
    let tmp = dir.join(format!("{STORE_FILE}.tmp"));
    std::fs::write(&tmp, text + "\n")?;
    std::fs::set_permissions(&tmp, std::fs::Permissions::from_mode(0o600))?;
    std::fs::rename(&tmp, dir.join(STORE_FILE))
}

fn new_id() -> String {
    let mut b = [0u8; 6];
    let _ = getrandom::fill(&mut b);
    b.iter().map(|x| format!("{x:02x}")).collect()
}

/// Add a folder (or refresh one already kept). Returns its id.
pub fn upsert(entries: &mut Vec<Entry>, path: &str, host: &str) -> Result<String, String> {
    if !path_ok(path) || !path_ok(host) {
        return Err("That folder cannot be used.".to_string());
    }
    if let Some(e) = entries.iter_mut().find(|e| e.path == path || e.host == host) {
        e.path = path.to_string();
        e.host = host.to_string();
        return Ok(e.id.clone());
    }
    if entries.len() >= MAX_FOLDERS {
        return Err(format!("At most {MAX_FOLDERS} folders can be added. Remove one first."));
    }
    let mut id = new_id();
    while entries.iter().any(|e| e.id == id) {
        id = new_id();
    }
    entries.push(Entry { id: id.clone(), path: path.to_string(), host: host.to_string() });
    Ok(id)
}

/// The sidecar's record line (agentic_os/desktop_folder_grants.py).
pub fn record_line(entries: &[Entry]) -> String {
    let list: Vec<serde_json::Value> =
        entries.iter().filter(|e| entry_ok(e)).map(|e| serde_json::json!({ "path": e.path, "host": e.host })).collect();
    format!("{}\n", serde_json::json!({ "folder_grants": list }))
}

/// `ok` when this process can list the folder now, `unavailable` otherwise (the permission was removed, the folder moved or deleted).
pub fn state_of(path: &str) -> &'static str {
    if std::fs::read_dir(path).is_ok() {
        "ok"
    } else {
        "unavailable"
    }
}

pub fn list_json(entries: &[Entry], state: impl Fn(&str) -> &'static str) -> String {
    let rows: Vec<serde_json::Value> =
        entries.iter().map(|e| serde_json::json!({ "id": e.id, "path": e.host, "state": state(&e.path) })).collect();
    serde_json::to_string(&rows).unwrap_or_else(|_| "[]".to_string())
}

/// A `file://` URI's path (percent-decoded), or None for anything else.
pub fn uri_path(uri: &str) -> Option<String> {
    let rest = uri.strip_prefix("file://")?;
    let rest = rest.strip_prefix("localhost").unwrap_or(rest);
    if !rest.starts_with('/') {
        return None;
    }
    let b = rest.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'%' {
            if i + 2 >= b.len() {
                return None;
            }
            let h = std::str::from_utf8(&b[i + 1..i + 3]).ok().and_then(|h| u8::from_str_radix(h, 16).ok())?;
            out.push(h);
            i += 3;
        } else {
            out.push(b[i]);
            i += 1;
        }
    }
    let p = String::from_utf8(out).ok()?;
    let p = if p.len() > 1 { p.trim_end_matches('/').to_string() } else { p };
    path_ok(&p).then_some(p)
}

/// The document id of a portal path (`/run/user/<uid>/doc/<id>/...`), or None for a folder the portal returned as itself.
pub fn doc_id(path: &str) -> Option<&str> {
    let mut parts = path.trim_start_matches('/').split('/');
    if parts.next()? != "run" || parts.next()? != "user" {
        return None;
    }
    let uid = parts.next()?;
    if uid.is_empty() || !uid.bytes().all(|b| b.is_ascii_digit()) || parts.next()? != "doc" {
        return None;
    }
    let id = parts.next()?;
    (!id.is_empty() && id != "by-app").then_some(id)
}

fn words(e: &dbus::Error) -> String {
    let name = e.name().unwrap_or("");
    if name == "org.freedesktop.DBus.Error.ServiceUnknown" || name == "org.freedesktop.DBus.Error.UnknownMethod" {
        "Your desktop has no file chooser portal (xdg-desktop-portal with a backend such as xdg-desktop-portal-gtk or -gnome), so the app \
         cannot ask you for a folder. Install one and sign in again. A USB drive can instead be allowed with \
         `snap connect railsapps:removable-media`."
            .to_string()
    } else {
        format!("The desktop's file chooser did not answer ({}).", if name.is_empty() { "unknown error" } else { name })
    }
}

/// Show the desktop's file chooser for folders and wait for the person. The chosen folders as `(path, host)`; empty when cancelled.
pub fn choose_folders() -> Result<Vec<(String, String)>, String> {
    let conn = LocalConnection::new_session().map_err(|e| words(&e))?;
    let token = format!("rdo{}", new_id());
    let sender = conn.unique_name().to_string();
    let expected = format!("/org/freedesktop/portal/desktop/request/{}/{}", sender.trim_start_matches(':').replace('.', "_"), token);
    let answer: Rc<RefCell<Option<(u32, Vec<String>)>>> = Rc::new(RefCell::new(None));
    // only the portal's answer on this request's own object path is taken (the bus resolves the portal's well-known name)
    let listen = |path: &str| {
        let seen = answer.clone();
        let rule = MatchRule::new_signal(IFACE_REQUEST, "Response").with_sender(PORTAL).with_path(DPath::from(path.to_string()));
        conn.add_match(rule, move |(code, results): (u32, PropMap), _, _| {
            let uris = results
                .get("uris")
                .and_then(|v| v.0.as_iter())
                .map(|it| it.filter_map(|x| x.as_str().map(str::to_string)).collect())
                .unwrap_or_default();
            *seen.borrow_mut() = Some((code, uris));
            false
        })
    };
    let mut watches = vec![listen(&expected).map_err(|e| words(&e))?];
    let mut options: HashMap<&str, Variant<Box<dyn RefArg>>> = HashMap::new();
    options.insert("handle_token", Variant(Box::new(token.clone())));
    options.insert("accept_label", Variant(Box::new("Allow access".to_string())));
    options.insert("modal", Variant(Box::new(true)));
    options.insert("multiple", Variant(Box::new(true)));
    options.insert("directory", Variant(Box::new(true)));
    let opened: Result<(DPath<'static>,), dbus::Error> = conn.with_proxy(PORTAL, PORTAL_PATH, CALL).method_call(
        IFACE_CHOOSER,
        "OpenFile",
        ("", "Choose the folders of documents the app may read", options),
    );
    match opened {
        Err(e) => {
            for w in watches {
                let _ = conn.remove_match(w);
            }
            return Err(words(&e));
        }
        // a portal older than handle_token answers on a path of its own choosing: listen there too
        Ok((handle,)) if &*handle != expected.as_str() => {
            if let Ok(w) = listen(&handle) {
                watches.push(w);
            }
        }
        Ok(_) => {}
    }
    let until = Instant::now() + CHOOSER_WAIT;
    while answer.borrow().is_none() && Instant::now() < until {
        let _ = conn.process(Duration::from_millis(500));
    }
    for w in watches {
        let _ = conn.remove_match(w);
    }
    let Some((code, uris)) = answer.borrow_mut().take() else {
        return Err("The file chooser did not answer in time.".to_string());
    };
    if code != 0 {
        return Ok(Vec::new()); // 1 = cancelled, 2 = ended otherwise: nothing chosen
    }
    let paths: Vec<String> = uris.iter().filter_map(|u| uri_path(u)).collect();
    let hosts = host_paths(&conn, &paths);
    Ok(paths.into_iter().map(|p| {
        let host = hosts.get(&p).cloned().unwrap_or_else(|| p.clone());
        (p, host)
    }).collect())
}

/// Where each portal path is on disk (Documents.GetHostPaths, document portal version 5); a path the portal did not export is itself.
fn host_paths(conn: &LocalConnection, paths: &[String]) -> HashMap<String, String> {
    let mut out = HashMap::new();
    let ids: Vec<String> = paths.iter().filter_map(|p| doc_id(p).map(str::to_string)).collect();
    if ids.is_empty() {
        return out;
    }
    let got: Result<(HashMap<String, Vec<u8>>,), dbus::Error> =
        conn.with_proxy(DOCUMENTS, DOCUMENTS_PATH, CALL).method_call(DOCUMENTS, "GetHostPaths", (ids,));
    let Ok((by_id,)) = got else { return out };
    for p in paths {
        let Some(id) = doc_id(p) else { continue };
        let Some(raw) = by_id.get(id) else { continue };
        let raw = raw.split(|b| *b == 0).next().unwrap_or(&[]);
        if let Ok(host) = String::from_utf8(raw.to_vec()) {
            // the host path of the document; the portal path may name a folder inside it (the chosen folder itself, as a rule)
            let inside = p.splitn(7, '/').nth(6).unwrap_or("");
            let host = if inside.is_empty() || host.ends_with(&format!("/{inside}")) { host } else { format!("{host}/{inside}") };
            if path_ok(&host) {
                out.insert(p.clone(), host);
            }
        }
    }
    out
}

#[derive(Default)]
struct State {
    dir: Option<PathBuf>,
    entries: Vec<Entry>,
}

/// The kept folders. One per app (Tauri managed state).
#[derive(Default)]
pub struct Grants(Mutex<State>);

impl Grants {
    fn lock(&self) -> MutexGuard<'_, State> {
        self.0.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub fn init(&self, dir: &Path) {
        let mut st = self.lock();
        st.dir = Some(dir.to_path_buf());
        st.entries = load(dir);
    }

    /// Keep folders the person just chose. Returns how many were added and the first error.
    pub fn add(&self, chosen: &[(String, String)]) -> (usize, Option<String>) {
        let mut st = self.lock();
        let Some(dir) = st.dir.clone() else { return (0, Some("The app has no configuration folder.".to_string())) };
        let (mut added, mut first_err) = (0, None);
        for (path, host) in chosen {
            if !std::fs::metadata(path).map(|m| m.is_dir()).unwrap_or(false) {
                first_err.get_or_insert("The app still cannot read that folder.".to_string());
                continue;
            }
            match upsert(&mut st.entries, path, host) {
                Ok(_) => added += 1,
                Err(e) => {
                    first_err.get_or_insert(e);
                }
            }
        }
        if added > 0 {
            if let Err(e) = save(&dir, &st.entries) {
                first_err.get_or_insert(format!("The folder list could not be saved: {}.", e.kind()));
            }
        }
        (added, first_err)
    }

    /// Show the desktop's file chooser (blocking: call it off the async runtime). Returns how many folders were added.
    pub fn choose(&self) -> Result<usize, String> {
        let chosen = choose_folders()?;
        match self.add(&chosen) {
            (n, None) => Ok(n),
            (0, Some(e)) => Err(e),
            (n, Some(e)) => Err(format!("{n} folder(s) added; another one was not: {e}")),
        }
    }

    /// Forget a folder: the app stops using it (the sidecar ends what it registered from it). The permission itself stays in the
    /// desktop's document store until the person removes it there.
    pub fn remove(&self, id: &str) -> Result<(), String> {
        let mut st = self.lock();
        let before = st.entries.len();
        st.entries.retain(|e| e.id != id);
        if st.entries.len() == before {
            return Err("That folder is not in the list.".to_string());
        }
        if let Some(dir) = st.dir.clone() {
            save(&dir, &st.entries).map_err(|e| format!("The folder list could not be saved: {}.", e.kind()))?;
        }
        Ok(())
    }

    pub fn record(&self) -> String {
        record_line(&self.lock().entries)
    }

    pub fn list_json(&self) -> String {
        list_json(&self.lock().entries, state_of)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tmp_dir(tag: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("rdo-portal-folders-{tag}-{}", new_id()));
        std::fs::create_dir_all(&d).unwrap();
        d
    }

    #[test]
    fn uris_and_document_ids_are_read_strictly() {
        assert_eq!(uri_path("file:///run/user/1000/doc/1a2b3c4d/qa%20docs/").as_deref(), Some("/run/user/1000/doc/1a2b3c4d/qa docs"));
        assert_eq!(uri_path("file:///media/user/QA-USB/docs").as_deref(), Some("/media/user/QA-USB/docs"));
        for bad in ["http://x/a", "file://host/a", "file:///", "file:///a/%0Ab", "file:///a/../b", "file:///a/%zz", "file:///a/%2"] {
            assert_eq!(uri_path(bad), None, "{bad}");
        }
        assert_eq!(doc_id("/run/user/1000/doc/1a2b3c4d/qa-docs"), Some("1a2b3c4d"));
        assert_eq!(doc_id("/run/user/1000/doc/by-app/snap.railsapps"), None);
        assert_eq!(doc_id("/media/user/QA-USB/docs"), None);
        assert_eq!(doc_id("/run/user/x/doc/1a2b/q"), None);
    }

    #[test]
    fn folders_are_kept_privately_listed_by_their_place_on_disk_and_survive_a_restart() {
        let dir = tmp_dir("store");
        let readable = tmp_dir("readable");
        let g = Grants::default();
        g.init(&dir);
        assert_eq!(g.list_json(), "[]");
        assert_eq!(g.record(), "{\"folder_grants\":[]}\n");
        let p = readable.to_str().unwrap().to_string();
        assert_eq!(g.add(&[(p.clone(), "/home/user/Documents/qa-docs".to_string()), ("/nope/x".to_string(), "/nope/x".to_string())]).0, 1);
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(std::fs::metadata(dir.join(STORE_FILE)).unwrap().permissions().mode() & 0o777, 0o600);
        }
        let rows: serde_json::Value = serde_json::from_str(&g.list_json()).unwrap();
        assert_eq!(rows[0]["path"], "/home/user/Documents/qa-docs");
        assert_eq!(rows[0]["state"], "ok");
        let rec: serde_json::Value = serde_json::from_str(g.record().trim_end()).unwrap();
        assert_eq!(rec, serde_json::json!({ "folder_grants": [{ "path": p, "host": "/home/user/Documents/qa-docs" }] }));
        // a restart: the same list from the file
        let g2 = Grants::default();
        g2.init(&dir);
        assert_eq!(g2.record(), g.record());
        // the permission removed outside the app: listed as not available, still sent (the sidecar explains it)
        std::fs::remove_dir_all(&readable).unwrap();
        let rows: serde_json::Value = serde_json::from_str(&g2.list_json()).unwrap();
        assert_eq!(rows[0]["state"], "unavailable");
        let id = rows[0]["id"].as_str().unwrap().to_string();
        g2.remove(&id).unwrap();
        assert!(g2.remove(&id).is_err());
        assert!(load(&dir).is_empty());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_tampered_store_keeps_only_well_formed_entries() {
        let dir = tmp_dir("tampered");
        let bad = serde_json::json!({ "v": 1, "folders": [
            { "id": "zzzzzzzzzzzz", "path": "/a", "host": "/a" },
            { "id": "0123456789ab", "path": "relative", "host": "/a" },
            { "id": "0123456789ab", "path": "/a", "host": "/b/../c" },
            { "id": "0123456789ab", "path": "/a\nb", "host": "/a" },
            { "id": "0123456789ab", "path": "/kept", "host": "/home/user/kept" },
            "not an object"
        ]});
        std::fs::write(dir.join(STORE_FILE), bad.to_string()).unwrap();
        let kept = load(&dir);
        assert_eq!(kept.len(), 1);
        assert_eq!(kept[0].host, "/home/user/kept");
        let _ = std::fs::remove_dir_all(&dir);
    }
}
