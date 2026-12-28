// Folders the user lets the Mac App Store flavour read (cargo feature `mas`; docs/release/MAC_APP_STORE.md section 12).
//
// In the App Sandbox the app can read its own container and nothing else, until the user picks a folder in the system's
// open panel (the "Choose folder…" button of the Folders view) or hands the app a folder through LaunchServices ("Open
// With", a drop on the Dock icon, `open -a`). macOS then gives THIS process access to that folder. The launcher keeps:
//
//   * an app-scoped, security-scoped, read-only bookmark per folder in `folder-grants.json` (0600) in the app's config
//     directory, inside the container. At each start the launcher resolves every bookmark and starts accessing its folder,
//     so the access survives a restart. A bookmark that macOS reports as stale is created again;
//   * the access itself, held from start to quit, or until the user removes the folder (stop accessing).
//
// The sidecar is a nested `app-sandbox` + `inherit` child and shares the launcher's sandbox. Measured on macOS 27.2:
// access the launcher starts reaches the already-running sidecar at once, and ends for it when the launcher stops
// accessing. The sidecar itself cannot resolve the app's bookmarks (CFError 259), because its signing identifier is not
// the app's, so it never gets one. It only learns WHICH folders are granted: one JSON line on its stdin (the tether pipe
// that only the launcher holds), `{"folder_grants": ["/path", ...]}`, at start and after every change. The sidecar uses the
// list to accept a typed path in Projects' Local files form without a Sidekick proposal; its folder policy still applies
// (agentic_os/desktop_folder_grants.py).
//
// The pure part (the file, the record line, the list the page shows) is compiled for the unit tests of both flavours; the
// AppKit/Foundation part only for the mas flavour.

use serde::{Deserialize, Serialize};
use std::path::Path;

/// The file in the app's config directory (the container in the sandbox) that keeps the bookmarks.
pub const STORE_FILE: &str = "folder-grants.json";
/// The most folders kept (the sidecar accepts at most 64 in one record).
pub const MAX_FOLDERS: usize = 32;
/// A bookmark is a few hundred bytes to a few kilobytes.
pub const MAX_BOOKMARK: usize = 64 * 1024;
/// Longest folder path kept.
pub const MAX_PATH: usize = 4096;

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Entry {
    /// 12 hex digits, random; the page refers to a folder by it.
    pub id: String,
    /// Where the folder was when the bookmark was last made or resolved (for display and for the sidecar's record).
    pub path: String,
    /// The bookmark, base64url without padding.
    pub bookmark: String,
}

fn id_ok(id: &str) -> bool {
    id.len() == 12 && id.bytes().all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
}

fn path_ok(path: &str) -> bool {
    !path.is_empty()
        && path.len() <= MAX_PATH
        && path.starts_with('/')
        && !path.trim_matches('/').is_empty()
        && !path.chars().any(|c| c.is_control())
}

fn entry_ok(e: &Entry) -> bool {
    id_ok(&e.id)
        && path_ok(&e.path)
        && crate::capability::b64url_decode(&e.bookmark).is_some_and(|b| !b.is_empty() && b.len() <= MAX_BOOKMARK)
}

/// The kept entries. A missing or unreadable file, or an entry that does not pass the checks, is nothing.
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

/// Write the entries (0600, replaced atomically).
pub fn save(dir: &Path, entries: &[Entry]) -> std::io::Result<()> {
    std::fs::create_dir_all(dir)?;
    let text = serde_json::to_string_pretty(&serde_json::json!({ "v": 1, "folders": entries })).map_err(std::io::Error::other)?;
    let tmp = dir.join(format!("{STORE_FILE}.tmp"));
    std::fs::write(&tmp, text + "\n")?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&tmp, std::fs::Permissions::from_mode(0o600))?;
    }
    std::fs::rename(&tmp, dir.join(STORE_FILE))
}

/// A fresh random id.
pub fn new_id() -> String {
    let mut b = [0u8; 6];
    let _ = getrandom::fill(&mut b);
    b.iter().map(|x| format!("{x:02x}")).collect()
}

/// Add (or, for a folder already kept, refresh) an entry. Returns its id, or an error when the list is full or the input is
/// not usable.
pub fn upsert(entries: &mut Vec<Entry>, path: &str, bookmark: &[u8]) -> Result<String, String> {
    if !path_ok(path) {
        return Err("That folder cannot be used.".to_string());
    }
    if bookmark.is_empty() || bookmark.len() > MAX_BOOKMARK {
        return Err("macOS did not give a usable bookmark for that folder.".to_string());
    }
    let b = crate::capability::b64url_encode(bookmark);
    if let Some(e) = entries.iter_mut().find(|e| e.path == path) {
        e.bookmark = b;
        return Ok(e.id.clone());
    }
    if entries.len() >= MAX_FOLDERS {
        return Err(format!("At most {MAX_FOLDERS} folders can be added. Remove one first."));
    }
    let mut id = new_id();
    while entries.iter().any(|e| e.id == id) {
        id = new_id();
    }
    entries.push(Entry { id: id.clone(), path: path.to_string(), bookmark: b });
    Ok(id)
}

/// The line the sidecar reads on its stdin (agentic_os/desktop_folder_grants.py): the folders it may read now, newline-terminated.
pub fn record_line<'a>(paths: impl IntoIterator<Item = &'a str>) -> String {
    let list: Vec<&str> = paths.into_iter().filter(|p| path_ok(p)).collect();
    format!("{}\n", serde_json::json!({ "folder_grants": list }))
}

/// One folder as the page shows it.
#[derive(Serialize)]
pub struct Row<'a> {
    pub id: &'a str,
    pub path: &'a str,
    /// `ok` (readable now) or `unavailable` (the bookmark no longer resolves: moved to the Trash, deleted, on a volume that is
    /// not mounted).
    pub state: &'static str,
}

pub fn list_json(rows: &[Row<'_>]) -> String {
    serde_json::to_string(rows).unwrap_or_else(|_| "[]".to_string())
}

// ── The AppKit / Foundation part: the mas flavour only ───────────────────────────────────────────────────────

#[cfg(feature = "mas")]
pub use native::Grants;

#[cfg(feature = "mas")]
mod native {
    use super::{load, record_line, save, upsert, Entry, Row};
    use objc2::rc::Retained;
    use objc2::runtime::Bool;
    use objc2::MainThreadMarker;
    use objc2_app_kit::{NSModalResponseOK, NSOpenPanel};
    use objc2_foundation::{NSData, NSString, NSURLBookmarkCreationOptions, NSURLBookmarkResolutionOptions, NSURL};
    use std::collections::HashMap;
    use std::path::{Path, PathBuf};
    use std::sync::{Mutex, MutexGuard};

    /// A folder this process is accessing. Dropping it gives the access back.
    struct Held(Retained<NSURL>);

    // SAFETY: NSURL is immutable and documented as safe to use from any thread; the only calls made on it from here
    // (start/stopAccessingSecurityScopedResource, path) have no thread affinity.
    unsafe impl Send for Held {}

    impl Drop for Held {
        fn drop(&mut self) {
            // SAFETY: balanced with the successful startAccessingSecurityScopedResource that made this value.
            unsafe { self.0.stopAccessingSecurityScopedResource() };
        }
    }

    fn path_of(url: &NSURL) -> Option<String> {
        url.path().map(|p| p.to_string())
    }

    /// An app-scoped, security-scoped, read-only bookmark of `url` (the process must have access to it).
    fn bookmark_of(url: &NSURL) -> Result<Vec<u8>, String> {
        let opts = NSURLBookmarkCreationOptions::WithSecurityScope | NSURLBookmarkCreationOptions::SecurityScopeAllowOnlyReadAccess;
        url.bookmarkDataWithOptions_includingResourceValuesForKeys_relativeToURL_error(opts, None, None)
            .map(|d| d.to_vec())
            .map_err(|e| format!("macOS refused a bookmark for that folder (error {}).", e.code()))
    }

    /// Resolve a bookmark and start accessing its folder: the held access, the folder's current path, and whether the bookmark
    /// should be created again.
    fn resolve(bookmark: &[u8]) -> Result<(Held, String, bool), String> {
        let data = NSData::with_bytes(bookmark);
        let opts = NSURLBookmarkResolutionOptions::WithSecurityScope
            | NSURLBookmarkResolutionOptions::WithoutUI
            | NSURLBookmarkResolutionOptions::WithoutMounting;
        let mut stale = Bool::NO;
        // SAFETY: `stale` is a valid pointer for the duration of the call.
        let url = unsafe { NSURL::URLByResolvingBookmarkData_options_relativeToURL_bookmarkDataIsStale_error(&data, opts, None, &mut stale) }
            .map_err(|e| format!("error {}", e.code()))?;
        let path = path_of(&url).ok_or_else(|| "no path".to_string())?;
        // SAFETY: plain Objective-C call on a valid NSURL; balanced by Held::drop.
        if !unsafe { url.startAccessingSecurityScopedResource() } {
            return Err("access refused".to_string());
        }
        Ok((Held(url), path, stale.as_bool()))
    }

    #[derive(Default)]
    struct State {
        dir: Option<PathBuf>,
        entries: Vec<Entry>,
        held: HashMap<String, Held>,
    }

    /// The kept folders and the access held for them. One per app (Tauri managed state).
    #[derive(Default)]
    pub struct Grants(Mutex<State>);

    impl Grants {
        fn lock(&self) -> MutexGuard<'_, State> {
            self.0.lock().unwrap_or_else(|e| e.into_inner())
        }

        /// At start: load the kept bookmarks from `dir`, resolve each one and start accessing its folder. A stale bookmark is
        /// created again, a moved folder's path is updated; a bookmark that no longer resolves stays listed as unavailable
        /// (the user removes it).
        pub fn init(&self, dir: &Path) {
            let mut st = self.lock();
            st.dir = Some(dir.to_path_buf());
            st.entries = load(dir);
            st.held.clear();
            let mut changed = false;
            let ids: Vec<String> = st.entries.iter().map(|e| e.id.clone()).collect();
            for id in ids {
                let Some(raw) = st.entries.iter().find(|e| e.id == id).and_then(|e| crate::capability::b64url_decode(&e.bookmark)) else {
                    continue;
                };
                let Ok((held, path, stale)) = resolve(&raw) else { continue };
                if stale {
                    if let Ok(fresh) = bookmark_of(&held.0) {
                        let e = st.entries.iter_mut().find(|e| e.id == id).expect("listed above");
                        e.bookmark = crate::capability::b64url_encode(&fresh);
                        changed = true;
                    }
                }
                let e = st.entries.iter_mut().find(|e| e.id == id).expect("listed above");
                if e.path != path && super::path_ok(&path) {
                    e.path = path;
                    changed = true;
                }
                st.held.insert(id, held);
            }
            if changed {
                let _ = save(dir, &st.entries);
            }
        }

        /// Keep folders the process has just been given access to (the open panel, or LaunchServices). Each bookmark is resolved
        /// at once and that access is held, so it is the same as after a restart. Returns how many were added and the first error.
        fn add_urls(&self, urls: &[Retained<NSURL>]) -> (usize, Option<String>) {
            let mut st = self.lock();
            let Some(dir) = st.dir.clone() else { return (0, Some("The app has no configuration folder.".to_string())) };
            let (mut added, mut first_err) = (0, None);
            for url in urls {
                let r = (|| {
                    if !url.isFileURL() {
                        return Err("Only folders on this Mac can be added.".to_string());
                    }
                    let raw = bookmark_of(url)?;
                    let (held, path, _stale) = resolve(&raw).map_err(|e| format!("macOS did not give access to that folder ({e})."))?;
                    if !std::fs::metadata(&path).map(|m| m.is_dir()).unwrap_or(false) {
                        return Err("That is not a folder.".to_string());
                    }
                    let id = upsert(&mut st.entries, &path, &raw)?;
                    st.held.insert(id, held);
                    Ok(())
                })();
                match r {
                    Ok(()) => added += 1,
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

        /// Folders handed to the app by LaunchServices ("Open With", a drop on the Dock icon, `open -a`): only directories.
        pub fn add_paths(&self, paths: &[PathBuf]) -> (usize, Option<String>) {
            let urls: Vec<Retained<NSURL>> = paths
                .iter()
                .filter(|p| p.is_dir())
                .filter_map(|p| p.to_str())
                .map(|p| NSURL::fileURLWithPath_isDirectory(&NSString::from_str(p), true))
                .collect();
            if urls.is_empty() {
                return (0, None);
            }
            self.add_urls(&urls)
        }

        /// Show the system's open panel for folders (main thread). Returns how many folders were added (0 when cancelled).
        pub fn choose(&self, mtm: MainThreadMarker) -> Result<usize, String> {
            let panel = NSOpenPanel::openPanel(mtm);
            panel.setCanChooseDirectories(true);
            panel.setCanChooseFiles(false);
            panel.setAllowsMultipleSelection(true);
            panel.setCanCreateDirectories(false);
            panel.setPrompt(Some(&NSString::from_str("Allow access")));
            panel.setMessage(Some(&NSString::from_str(
                "Choose the folders of documents that Projects may read. You can remove a folder at any time in the Folders view.",
            )));
            if panel.runModal() != NSModalResponseOK {
                return Ok(0);
            }
            let urls: Vec<Retained<NSURL>> = panel.URLs().to_vec();
            match self.add_urls(&urls) {
                (n, None) => Ok(n),
                (0, Some(e)) => Err(e),
                (n, Some(e)) => Err(format!("{n} folder(s) added; another one was not: {e}")),
            }
        }

        /// Forget a folder: stop accessing it and delete its bookmark.
        pub fn remove(&self, id: &str) -> Result<(), String> {
            let mut st = self.lock();
            let before = st.entries.len();
            st.entries.retain(|e| e.id != id);
            if st.entries.len() == before {
                return Err("That folder is not in the list.".to_string());
            }
            st.held.remove(id); // drop: stop accessing
            let dir = st.dir.clone();
            if let Some(dir) = dir {
                save(&dir, &st.entries).map_err(|e| format!("The folder list could not be saved: {}.", e.kind()))?;
            }
            Ok(())
        }

        /// The sidecar's record: the folders the launcher is accessing now.
        pub fn record(&self) -> String {
            let st = self.lock();
            record_line(st.entries.iter().filter(|e| st.held.contains_key(&e.id)).map(|e| e.path.as_str()))
        }

        pub fn list_json(&self) -> String {
            let st = self.lock();
            let rows: Vec<Row<'_>> = st
                .entries
                .iter()
                .map(|e| Row { id: &e.id, path: &e.path, state: if st.held.contains_key(&e.id) { "ok" } else { "unavailable" } })
                .collect();
            super::list_json(&rows)
        }
    }

    #[cfg(test)]
    mod tests {
        use super::*;

        // Outside the sandbox every folder is readable, but the calls are the same: a security-scoped bookmark is made, resolved,
        // accessed and given back. The sandboxed behaviour is measured in docs/release/MAC_APP_STORE.md section 12.
        #[test]
        fn a_folder_is_kept_resolved_again_after_a_restart_and_removed() {
            let base = std::env::temp_dir().join(format!("rdo-grants-{}", super::super::new_id()));
            let docs = base.join("contracts");
            std::fs::create_dir_all(&docs).unwrap();
            let docs = std::fs::canonicalize(&docs).unwrap();
            let cfg = base.join("cfg");
            let g = Grants::default();
            g.init(&cfg);
            assert_eq!(g.list_json(), "[]");
            assert_eq!(g.add_paths(&[docs.clone(), base.join("missing")]), (1, None));
            let rows: serde_json::Value = serde_json::from_str(&g.list_json()).unwrap();
            assert_eq!(rows[0]["path"], docs.to_str().unwrap());
            assert_eq!(rows[0]["state"], "ok");
            assert_eq!(g.record(), record_line([docs.to_str().unwrap()]));
            // a restart: a new state from the same file
            let g2 = Grants::default();
            g2.init(&cfg);
            assert_eq!(g2.record(), g.record());
            let id = rows[0]["id"].as_str().unwrap().to_string();
            g2.remove(&id).unwrap();
            assert_eq!(g2.record(), record_line([]));
            assert!(g2.remove(&id).is_err());
            assert!(load(&cfg).is_empty());
            // a folder that is gone stays listed as unavailable until it is removed
            assert_eq!(g.add_paths(&[docs.clone()]), (1, None));
            std::fs::remove_dir_all(&docs).unwrap();
            let g3 = Grants::default();
            g3.init(&cfg);
            let rows: serde_json::Value = serde_json::from_str(&g3.list_json()).unwrap();
            assert_eq!(rows[0]["state"], "unavailable");
            assert_eq!(g3.record(), record_line([]));
            let _ = std::fs::remove_dir_all(&base);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tmp_dir(tag: &str) -> std::path::PathBuf {
        let d = std::env::temp_dir().join(format!("rdo-folder-grants-{tag}-{}", new_id()));
        std::fs::create_dir_all(&d).unwrap();
        d
    }

    #[test]
    fn entries_are_saved_privately_and_bad_ones_are_dropped_on_load() {
        let dir = tmp_dir("store");
        assert!(load(&dir).is_empty());
        let mut v = Vec::new();
        let id = upsert(&mut v, "/Users/example/Downloads/contracts", b"bookmark-bytes").unwrap();
        assert!(id_ok(&id));
        assert_eq!(upsert(&mut v, "/Users/example/Downloads/contracts", b"newer").unwrap(), id, "the same folder keeps its id");
        assert_eq!(v.len(), 1);
        save(&dir, &v).unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(std::fs::metadata(dir.join(STORE_FILE)).unwrap().permissions().mode() & 0o777, 0o600);
        }
        assert_eq!(load(&dir), v);
        let tampered = serde_json::json!({ "v": 1, "folders": [
            { "id": "zzzzzzzzzzzz", "path": "/a", "bookmark": "AAAA" },
            { "id": "0123456789ab", "path": "relative", "bookmark": "AAAA" },
            { "id": "0123456789ab", "path": "/", "bookmark": "AAAA" },
            { "id": "0123456789ab", "path": "/a\nb", "bookmark": "AAAA" },
            { "id": "0123456789ab", "path": "/a", "bookmark": "not base64!" },
            { "id": "0123456789ab", "path": "/a", "bookmark": "" },
            { "id": "0123456789ab", "path": "/kept", "bookmark": "AAAA" },
            { "id": "0123456789ab", "path": "/dup-id", "bookmark": "AAAA" },
            "not an object"
        ]});
        std::fs::write(dir.join(STORE_FILE), tampered.to_string()).unwrap();
        let kept = load(&dir);
        assert_eq!(kept.len(), 1);
        assert_eq!(kept[0].path, "/kept");
        std::fs::write(dir.join(STORE_FILE), "not json").unwrap();
        assert!(load(&dir).is_empty());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn the_list_is_bounded_and_unusable_input_is_refused() {
        let mut v = Vec::new();
        for i in 0..MAX_FOLDERS {
            upsert(&mut v, &format!("/f/{i}"), b"x").unwrap();
        }
        assert!(upsert(&mut v, "/f/one-more", b"x").is_err());
        assert!(upsert(&mut Vec::new(), "relative", b"x").is_err());
        assert!(upsert(&mut Vec::new(), "/a", b"").is_err());
        assert!(upsert(&mut Vec::new(), "/a", &vec![0u8; MAX_BOOKMARK + 1]).is_err());
        let ids: std::collections::HashSet<_> = v.iter().map(|e| e.id.clone()).collect();
        assert_eq!(ids.len(), MAX_FOLDERS);
    }

    #[test]
    fn the_sidecar_record_is_one_json_line_with_absolute_paths_only() {
        let line = record_line(["/Users/example/Downloads/contracts", "relative", "/", "/x\ny", "/Volumes/Docs/2026 \"q\""]);
        assert!(line.ends_with('\n') && line.matches('\n').count() == 1);
        let v: serde_json::Value = serde_json::from_str(line.trim_end()).unwrap();
        assert_eq!(v, serde_json::json!({ "folder_grants": ["/Users/example/Downloads/contracts", "/Volumes/Docs/2026 \"q\""] }));
        assert_eq!(record_line([]), "{\"folder_grants\":[]}\n");
    }

    #[test]
    fn the_page_gets_ids_paths_and_a_state_word_only() {
        let rows = [Row { id: "0123456789ab", path: "/a/<b>", state: "ok" }];
        let v: serde_json::Value = serde_json::from_str(&list_json(&rows)).unwrap();
        assert_eq!(v, serde_json::json!([{ "id": "0123456789ab", "path": "/a/<b>", "state": "ok" }]));
    }
}
