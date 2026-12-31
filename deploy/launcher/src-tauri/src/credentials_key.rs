// The master key of the app's encrypted credential store, in EVERY desktop build.
//
// The credentials a person enters (a model's API key, an app's token) are kept as AES-GCM encrypted files in the app's own
// state directory (agentic_os/secrets/stores.py EncryptedFileSecretStore, opened by agentic_os/desktop_credentials.py behind a
// ProductionCredentialBroker). The files are useless without their 32-byte master key, and the key never sits beside them:
// it lives in the operating system's own secret store, which this launcher creates on the first start and alone reads:
//
//   macOS    a generic-password Keychain item (Security framework, SecItemCopyMatching / SecItemAdd; not the `security`
//            command). The Mac App Store flavour keeps the item it always had (service io.redevops.agentic-apps.credentials),
//            the default flavour has its own (io.redevops.agentic-apps.r0prime.credentials), so the two builds never share
//            or overwrite each other's key.
//   Windows  a generic credential in Windows Credential Manager (CredReadW / CredWriteW), which Windows encrypts for the
//            signed-in user (DPAPI).
//   Linux    an item in the desktop's keyring through the Secret Service API (org.freedesktop.secrets on the session bus:
//            GNOME Keyring, KWallet, KeePassXC). Only when NO Secret Service answers (no session bus, nothing owns the name,
//            or the strict snap without the password-manager-service interface) the key is kept in a file instead:
//            `<app data dir>/credentials-key`, mode 0600 in a 0700 directory. The sidecar is told so and the screens say
//            plainly that anyone who can read this user's files can read the keys. A key file that exists is always used
//            first, so the keys it protects stay readable if a Secret Service appears later.
//
// Once a key is established, a non-secret note of WHERE (`<app data dir>/credentials-key.where`) makes every later start use
// that store or stop with words: a keyring that does not answer today (KeePassXC not started yet, a start over SSH without a
// session bus) never leads to a new key file that would orphan the saved keys. A new key is never made while the sidecar's
// encrypted credentials exist (they would be unreadable with it). Two starts of the app obtain the key one after the other
// (a lock file beside the note), and what is stored after a create is read back and used.
//
// The key reaches the sidecar only on its stdin, the tether pipe that only the launcher holds: one JSON line,
// `{"credentials_key": "<base64url>", "credentials_store": "<kind>"}`, sent once right after the start and before the
// folder-grants record. A `model` or `config` command started by the launcher gets the same two values inside the one JSON
// request it reads on stdin. Never on a command line, in the environment, in a file other than the key file above, or in a
// log; the page never sees it.
//
// Debug builds only: RDO_CREDENTIALS_ITEM_SERVICE names a scratch item (service / target / application) for tests. It can
// never name one of the app's real items, and a release build ignores it.
//
// The pure parts (obtaining a key from an item, the record line, the item names, the key file) are compiled and unit tested
// on every platform with fakes and temporary directories; each OS item is compiled only on its own OS.

use std::path::{Path, PathBuf};

/// The key length: AES-256.
pub const KEY_LEN: usize = 32;
/// The Keychain item of the Mac App Store flavour (unchanged since 1.0.0: existing Store installations keep their keys).
pub const MAS_SERVICE: &str = "io.redevops.agentic-apps.credentials";
/// The item of every other build (default flavour on macOS, Windows, Linux).
pub const DEFAULT_SERVICE: &str = "io.redevops.agentic-apps.r0prime.credentials";
/// The account of the generic password (macOS), the second half of the credential target (Windows) and the `purpose`
/// attribute (Secret Service).
pub const ACCOUNT: &str = "credential-store-master-key-v1";
/// The label a person sees for the item in Keychain Access, Credential Manager or their keyring.
pub const LABEL: &str = "rAIls Apps credential store key";
/// The JSON keys of the record line the sidecar reads (agentic_os/desktop_credentials.py).
pub const RECORD_KEY: &str = "credentials_key";
pub const STORE_KEY: &str = "credentials_store";
/// The debug-build override of the item name (scratch items for tests).
pub const OVERRIDE_ENV: &str = "RDO_CREDENTIALS_ITEM_SERVICE";
/// The key file's name in the app's data directory (Linux without a Secret Service only).
#[cfg_attr(not(target_os = "linux"), allow(dead_code))]
pub const KEY_FILE: &str = "credentials-key";

/// Where the master key is kept (each build constructs the kinds of its own platform).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[allow(dead_code)]
pub enum StoreKind {
    MacosKeychain,
    WindowsCredentialManager,
    SecretService,
    KeyFile,
}

impl StoreKind {
    /// The value of `credentials_store` in the record (agentic_os/desktop_credentials.py).
    pub fn as_str(self) -> &'static str {
        match self {
            StoreKind::MacosKeychain => "macos-keychain",
            StoreKind::WindowsCredentialManager => "windows-credential-manager",
            StoreKind::SecretService => "secret-service",
            StoreKind::KeyFile => "key-file",
        }
    }
}

/// The real item name of this build: the Store's for the mas flavour, the shared default otherwise.
pub fn default_service(mas: bool) -> &'static str {
    if mas {
        MAS_SERVICE
    } else {
        DEFAULT_SERVICE
    }
}

/// The item name to use. `override_` (the value of OVERRIDE_ENV) is honoured only in a debug build and only when it is a
/// plain name (1-128 of letters, digits, `.`, `_`, `-`) that is not one of the app's real items (`io.redevops.agentic-apps*`).
pub fn item_service(mas: bool, debug: bool, override_: Option<&str>) -> String {
    if debug {
        if let Some(o) = override_.map(str::trim) {
            let plain = !o.is_empty() && o.len() <= 128 && o.bytes().all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b));
            if plain && !o.starts_with("io.redevops.agentic-apps") {
                return o.to_string();
            }
        }
    }
    default_service(mas).to_string()
}

/// The item name of this process (see `item_service`).
pub fn service() -> String {
    item_service(cfg!(feature = "mas"), cfg!(debug_assertions), std::env::var(OVERRIDE_ENV).ok().as_deref())
}

/// Bytes of a key read from a store: zeroed when dropped. (What the OS keeps elsewhere cannot be zeroed from here: CFData's
/// own buffer on macOS, the D-Bus message buffers on Linux, the kernel's pipe buffers.)
pub struct Secret(Vec<u8>);

impl Secret {
    pub fn new(v: Vec<u8>) -> Self {
        Self(v)
    }
}

impl std::ops::Deref for Secret {
    type Target = [u8];
    fn deref(&self) -> &[u8] {
        &self.0
    }
}

impl Drop for Secret {
    fn drop(&mut self) {
        zero_bytes(&mut self.0);
    }
}

impl std::fmt::Debug for Secret {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "Secret({} bytes)", self.0.len())
    }
}

/// Text that carries the key (its base64 form, a record or request line): zeroed when dropped.
pub struct SecretString(String);

impl SecretString {
    pub fn new(s: String) -> Self {
        Self(s)
    }
}

impl std::ops::Deref for SecretString {
    type Target = str;
    fn deref(&self) -> &str {
        &self.0
    }
}

impl Drop for SecretString {
    fn drop(&mut self) {
        zero_string(&mut self.0);
    }
}

impl std::fmt::Debug for SecretString {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("SecretString(..)")
    }
}

/// Overwrite `b` with zeros (volatile, so that the compiler keeps the writes).
pub fn zero_bytes(b: &mut [u8]) {
    for x in b.iter_mut() {
        // SAFETY: a plain write to memory the caller owns.
        unsafe { std::ptr::write_volatile(x, 0) };
    }
}

/// Overwrite a String's bytes with zeros (ASCII NULs keep it valid UTF-8) before it is dropped.
pub fn zero_string(s: &mut String) {
    // SAFETY: zero bytes are valid UTF-8.
    zero_bytes(unsafe { s.as_mut_vec() });
}

/// Where the master key is kept. The real ones are the OS items below; the tests use fakes.
pub trait KeyItem {
    /// The item's data, or None when there is no item.
    fn read(&self) -> Result<Option<Secret>, String>;
    /// Create the item with `data`. Ok(false): an item already exists (another start created it first). The caller reads the
    /// item back either way and uses what is stored.
    fn create(&self, data: &[u8]) -> Result<bool, String>;
}

/// The master key, held in memory only. Zeroed when dropped; never printed. Copies of it that travel are zeroed too
/// (`Secret`, `SecretString`); see `Secret` for what cannot be.
pub struct MasterKey([u8; KEY_LEN]);

impl MasterKey {
    fn from_slice(data: &[u8]) -> Option<Self> {
        let mut k = [0u8; KEY_LEN];
        if data.len() != KEY_LEN {
            return None;
        }
        k.copy_from_slice(data);
        Some(Self(k))
    }

    /// The value as it travels on the pipe: base64url without padding.
    pub fn encoded(&self) -> SecretString {
        SecretString::new(crate::capability::b64url_encode(&self.0))
    }

    /// The sidecar's record line, newline-terminated: the key and where it is kept.
    pub fn record_line(&self, kind: StoreKind) -> SecretString {
        let enc = self.encoded();
        let mut obj = serde_json::Map::new();
        obj.insert(RECORD_KEY.to_string(), serde_json::Value::String(enc.to_string()));
        obj.insert(STORE_KEY.to_string(), serde_json::Value::String(kind.as_str().to_string()));
        let line = SecretString::new(format!("{}\n", serde_json::Value::Object(obj.clone())));
        take_and_zero(&mut obj, RECORD_KEY);
        line
    }
}

/// Remove `name` from a JSON map and zero its text (the map is about to be dropped; serde_json would not zero it).
pub fn take_and_zero(map: &mut serde_json::Map<String, serde_json::Value>, name: &str) {
    if let Some(serde_json::Value::String(mut v)) = map.remove(name) {
        zero_string(&mut v);
    }
}

impl Clone for MasterKey {
    fn clone(&self) -> Self {
        Self(self.0)
    }
}

impl Drop for MasterKey {
    fn drop(&mut self) {
        zero_bytes(&mut self.0);
    }
}

impl std::fmt::Debug for MasterKey {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("MasterKey(..)")
    }
}

const UNUSABLE: &str = "The app's credential key is not usable, so saved keys cannot be opened. Nothing was changed.";

/// The master key from `item`, created on the first start: read; when there is no item, make 32 random bytes and create
/// it, then read back what is stored (another start may have created it in the meantime: its key is the one used). An item
/// of the wrong size is never overwritten (that would make every saved credential unreadable for good): it is an error.
pub fn obtain(item: &dyn KeyItem, random: &mut dyn FnMut(&mut [u8]) -> Result<(), String>) -> Result<MasterKey, String> {
    obtain_checked(item, random, &|| Ok(()))
}

/// `obtain`, where `may_create` is asked before a new key is made: an Err (saved credentials exist that only the missing key
/// opens) stops the start with those words, and nothing is created.
pub fn obtain_checked(
    item: &dyn KeyItem,
    random: &mut dyn FnMut(&mut [u8]) -> Result<(), String>,
    may_create: &dyn Fn() -> Result<(), String>,
) -> Result<MasterKey, String> {
    if let Some(data) = item.read()? {
        return MasterKey::from_slice(&data).ok_or_else(|| UNUSABLE.to_string());
    }
    may_create()?;
    let mut fresh = MasterKey([0u8; KEY_LEN]);
    random(&mut fresh.0)?;
    if fresh.0.iter().all(|b| *b == 0) {
        return Err("The system gave no random bytes for the credential key.".to_string());
    }
    item.create(&fresh.0)?;
    drop(fresh);
    // what is stored is the key, whoever stored it
    match item.read()? {
        Some(data) => MasterKey::from_slice(&data).ok_or_else(|| UNUSABLE.to_string()),
        None => Err("The credential key could not be created.".to_string()),
    }
}

/// The OS random source.
pub fn os_random(buf: &mut [u8]) -> Result<(), String> {
    getrandom::fill(buf).map_err(|e| format!("The system gave no random bytes for the credential key ({e})."))
}

/// The key and its store once read, for the rest of the run (one read of the OS store per run). One per app (Tauri state).
#[derive(Default)]
pub struct Cache(std::sync::Mutex<Option<(MasterKey, StoreKind)>>);

impl Cache {
    /// The key, from `get` the first time.
    pub fn get_or(&self, get: impl FnOnce() -> Result<(MasterKey, StoreKind), String>) -> Result<(MasterKey, StoreKind), String> {
        let mut g = self.0.lock().unwrap_or_else(|e| e.into_inner());
        if let Some((k, kind)) = g.as_ref() {
            return Ok((k.clone(), *kind));
        }
        let (k, kind) = get()?;
        *g = Some((k.clone(), kind));
        Ok((k, kind))
    }

    /// The key, read from `item` (or created) the first time.
    #[cfg_attr(not(test), allow(dead_code))]
    pub fn get_or_obtain(&self, item: &dyn KeyItem, kind: StoreKind) -> Result<(MasterKey, StoreKind), String> {
        self.get_or(|| obtain(item, &mut os_random).map(|k| (k, kind)))
    }

    /// Whether a key was obtained in this run.
    #[allow(dead_code)]
    pub fn has_key(&self) -> bool {
        self.0.lock().unwrap_or_else(|e| e.into_inner()).is_some()
    }
}

/// errSecMissingEntitlement: a build without a keychain access group asked the data protection keychain.
pub const SEC_MISSING_ENTITLEMENT: i32 = -34018;

/// The order of a read of the macOS item (pure, so it is tested on every platform). `dp` is the data protection keychain's
/// answer, `login` asks the login keychain. A found item is used. errSecMissingEntitlement there means a build without the
/// entitlement: the login keychain holds its item. "Not found" there also leads to the login keychain in a build without
/// the entitlement (macOS 27 answers a read so, while the add there still gets errSecMissingEntitlement and the item goes to
/// the login keychain), never in the Store build (`mas`), whose item has always been in the data protection keychain. Any
/// other status is returned as it is.
#[cfg_attr(not(any(test, target_os = "macos")), allow(dead_code))]
pub fn keychain_read_order<T>(dp: Result<Option<T>, i32>, login: impl FnOnce() -> Result<Option<T>, i32>, mas: bool) -> Result<Option<T>, i32> {
    match dp {
        Ok(Some(v)) => Ok(Some(v)),
        Ok(None) if !mas => login(),
        Ok(None) => Ok(None),
        Err(SEC_MISSING_ENTITLEMENT) => login(),
        Err(s) => Err(s),
    }
}

/// The secret store of this platform, as a sentence names it: never "keychain" on Windows or Linux (B8-01 W-C2; the sidecar's
/// agentic_os/desktop_credentials.py STORE_NAME says the same).
#[cfg(target_os = "macos")]
pub const STORE_NAME: &str = "the computer's keychain";
#[cfg(target_os = "windows")]
pub const STORE_NAME: &str = "Windows Credential Manager";
#[cfg(not(any(target_os = "macos", target_os = "windows")))]
pub const STORE_NAME: &str = "your desktop's keyring";
/// The app's own entry in that store.
#[cfg(target_os = "macos")]
pub const STORE_ITEM: &str = "the keychain item";
#[cfg(target_os = "windows")]
pub const STORE_ITEM: &str = "the app's entry in Windows Credential Manager";
#[cfg(not(any(target_os = "macos", target_os = "windows")))]
pub const STORE_ITEM: &str = "the app's item in your keyring";

/// What a Start or an action says when the OS store did not answer in time.
#[cfg(target_os = "macos")]
pub const KEY_TIMEOUT: &str = "The computer's keychain did not answer in time (it may be waiting for you to unlock it), so saved keys \
     cannot be used for now. Answer its prompt, then try again.";
#[cfg(target_os = "windows")]
pub const KEY_TIMEOUT: &str = "Windows Credential Manager did not answer in time, so saved keys cannot be used for now. Try again in a \
     moment.";
#[cfg(not(any(target_os = "macos", target_os = "windows")))]
pub const KEY_TIMEOUT: &str = "Your desktop's keyring did not answer in time (it may be waiting for you to unlock it), so saved keys \
     cannot be used for now. Answer its prompt, then try again.";

/// The lock file that makes this the one running copy of the app.
pub const INSTANCE_FILE: &str = "launcher.lock";

/// Whether this process is the one running copy of the app.
pub enum Instance {
    /// It is: the lock is held while the file stays open.
    Only(std::fs::File),
    /// Another copy runs.
    Another,
    /// The folder could not be locked (a file system without locks): not known, the app goes on.
    Unknown,
}

/// Take the single-instance lock in the app's data directory.
pub fn instance_lock(data_dir: &Path) -> Instance {
    if crate::opener::ensure_private_dir(data_dir).is_err() {
        return Instance::Unknown;
    }
    let Ok(f) = std::fs::OpenOptions::new().read(true).write(true).create(true).truncate(false).open(data_dir.join(INSTANCE_FILE)) else {
        return Instance::Unknown;
    };
    match f.try_lock() {
        Ok(()) => Instance::Only(f),
        Err(std::fs::TryLockError::WouldBlock) => Instance::Another,
        Err(_) => Instance::Unknown,
    }
}

/// The empty file a second copy leaves for the running one, meaning "show your window" (review N7: a second double-click must
/// not look like nothing happened). It carries nothing; the running copy only shows and focuses its own window.
pub const SHOW_REQUEST_FILE: &str = "launcher.show";

/// Ask the running copy to show its window (a second copy, before it exits).
pub fn request_show(data_dir: &Path) -> bool {
    let mut opts = std::fs::OpenOptions::new();
    opts.write(true).create(true).truncate(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600).custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC);
    }
    opts.open(data_dir.join(SHOW_REQUEST_FILE)).is_ok()
}

/// Whether a show request was waiting (it is removed, so one request shows the window once).
pub fn take_show_request(data_dir: &Path) -> bool {
    std::fs::remove_file(data_dir.join(SHOW_REQUEST_FILE)).is_ok()
}

// ── Which store holds the key, and the credentials it protects ─────────────────────────────────────────────────

/// The non-secret marker, in the app's data directory, of which store the key was established in.
pub const MARKER_FILE: &str = "credentials-key.where";
/// The lock file that makes two starts of the app obtain the key one after the other.
pub const LOCK_FILE: &str = "credentials-key.lock";
/// The sidecar's application id (agentic_os/desktop_sources.py APP_ID) and the folder of its encrypted credentials
/// (agentic_os/desktop_credentials.py SUBDIR).
pub const SIDECAR_APP_ID: &str = "io.redevops.agentic-apps";
pub const RECORDS_SUBDIR: &str = "credentials";
/// The walk that looks for saved credentials is bounded.
const RECORDS_MAX_DEPTH: usize = 8;
const RECORDS_MAX_ENTRIES: usize = 20_000;

/// Where the sidecar keeps the encrypted credentials, computed the way the sidecar computes it (`default_root`: the
/// per-user state directory of the platform, `<app id>/credentials`), from the environment the sidecar is given.
pub fn records_dir_for(os: &str, get: &dyn Fn(&str) -> Option<String>) -> Option<PathBuf> {
    let home = get("HOME").filter(|h| !h.trim().is_empty());
    let base = match os {
        "macos" => PathBuf::from(home?).join("Library").join("Application Support"),
        "windows" => match get("LOCALAPPDATA").filter(|v| !v.trim().is_empty()) {
            Some(l) => PathBuf::from(l),
            None => PathBuf::from(home.or_else(|| get("USERPROFILE"))?).join("AppData").join("Local"),
        },
        _ => match get("XDG_STATE_HOME").map(|v| v.trim().to_string()).filter(|v| v.starts_with('/')) {
            Some(x) => PathBuf::from(x),
            None => PathBuf::from(home?).join(".local").join("state"),
        },
    };
    Some(base.join(SIDECAR_APP_ID).join(RECORDS_SUBDIR))
}

/// This process's records folder (see `records_dir_for`).
pub fn records_dir() -> Option<PathBuf> {
    records_dir_for(std::env::consts::OS, &|k| std::env::var(k).ok())
}

/// The sidecar's key check value beside the records (agentic_os/desktop_credentials.py CHECK_FILE): written with the first key
/// that opened the store, also when nothing is saved yet.
pub const KEY_CHECK_FILE: &str = "key-check";

/// What the records folder holds, as far as making a new key is concerned.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Records {
    /// Nothing that belongs to an earlier key: a new key may be made.
    None,
    /// No saved credential, but a key check value of an earlier key: a new key would be refused by the sidecar, and nothing
    /// is lost by setting the folder aside.
    CheckOnly,
    /// Saved credentials (or a folder that could not be read: there may be some).
    Saved,
}

/// What `dir` holds (see `Records`). A saved credential is a regular `*.enc` file; a key check value is a non-empty regular
/// `key-check` entry at the top (an empty regular file is a torn write the sidecar replaces, it names no key). Symlinks are
/// not followed. A folder that cannot be read, or a walk past its bounds, counts as Saved (the caller then creates no key).
pub fn records_state(dir: &Path) -> Records {
    fn walk(d: &Path, depth: usize, seen: &mut usize) -> bool {
        let rd = match std::fs::read_dir(d) {
            Ok(rd) => rd,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound && depth == 0 => return false,
            Err(_) => return true,
        };
        for entry in rd {
            *seen += 1;
            if *seen > RECORDS_MAX_ENTRIES {
                return true;
            }
            let Ok(entry) = entry else { return true };
            let Ok(ft) = entry.file_type() else { return true };
            if ft.is_symlink() {
                continue;
            }
            let p = entry.path();
            if ft.is_file() && p.extension().is_some_and(|x| x == "enc") {
                return true;
            }
            if ft.is_dir() {
                if depth + 1 >= RECORDS_MAX_DEPTH || walk(&p, depth + 1, seen) {
                    return true;
                }
            }
        }
        false
    }
    let mut seen = 0usize;
    if walk(dir, 0, &mut seen) {
        return Records::Saved;
    }
    match std::fs::symlink_metadata(dir.join(KEY_CHECK_FILE)) {
        Ok(md) if md.is_file() && md.len() == 0 => Records::None,
        // a check value, or a link the sidecar refuses to read under that name: deleting it loses nothing
        Ok(md) if md.is_file() || md.file_type().is_symlink() => Records::CheckOnly,
        Ok(_) => Records::Saved, // a directory or other odd entry under that name: do not guess
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Records::None,
        Err(_) => Records::Saved,
    }
}

/// Whether anything of an earlier key is under `dir`: a saved credential or the key check value (`records_state`).
#[cfg(test)]
pub fn records_exist(dir: &Path) -> bool {
    records_state(dir) != Records::None
}

/// How the launcher's words begin for a cause that unlocking the store or answering its prompt does not fix: the store's item is
/// missing (`records_words`), the key file is gone or the key was kept in another store (`marker_words`). Each gives its own way out.
const ITEM_MISSING_LEAD: &str = "Saved keys exist in";
const CHECK_ONLY_LEAD: &str = "The app's credentials folder";
const KEY_FILE_GONE_LEAD: &str = "The key that opens your saved keys was kept in a key file";
const OTHER_STORE_LEAD: &str = "The key that opens your saved keys was kept in another store";

/// Whether `why` (the launcher's reason no key was read) is a cause that unlocking the store or answering a prompt does not fix
/// (see ITEM_MISSING_LEAD): the home then adds no unlock step after the cause's own way out (B8-01 N-D4).
pub fn unlock_does_not_help(why: &str) -> bool {
    [ITEM_MISSING_LEAD, CHECK_ONLY_LEAD, KEY_FILE_GONE_LEAD, OTHER_STORE_LEAD].iter().any(|lead| why.starts_with(lead))
}

/// Why no key was made, what is lost, and how to start again (the folder is named, so it can be found also inside the Mac
/// App Store container).
fn records_words(dir: &Path, state: Records) -> String {
    let d = dir.display();
    if state == Records::CheckOnly {
        return format!(
            "{CHECK_ONLY_LEAD} {d} was set up with a key that is missing from {STORE_NAME}, so no new \
             key was made. Nothing was changed. That folder holds no saved keys, so nothing is lost by starting it again: quit \
             the app, move the folder {d} away (or delete the file {KEY_CHECK_FILE} in it), then start the app again. A new key \
             and a new credentials folder are then set up."
        );
    }
    format!(
        "{ITEM_MISSING_LEAD} {d}, but the key that opens them is missing from {STORE_NAME}, so no new key was made \
         (it could not open them). Nothing was changed. If {STORE_ITEM} can be restored (from a backup, or the computer \
         and user they were saved on), restore it, then press Start & open in the app's window again. To start again without them \
         instead: quit the app, \
         move the folder {d} away, then start the app again. The model keys and app connection keys saved in it are then lost \
         to the app and must be entered again; the folder you moved stays as it was, so it can be put back if the key is found."
    )
}

/// The label of the sidecar's key check value (agentic_os/desktop_credentials.py `_CHECK_LABEL`).
const KEY_CHECK_LABEL: &[u8] = b"aos.desktop-credentials.key-check/v1";
/// The longest key check file the sidecar reads (`_CHECK_MAX`).
const KEY_CHECK_MAX: u64 = 256;

/// The key check value of `key` as the sidecar writes it (`_check_value`): "v1:" and the lower-case hex HMAC-SHA256 of a fixed
/// label under the key. It names the key without revealing it.
fn key_check_value(key: &MasterKey) -> Vec<u8> {
    let mac = crate::capability::hmac_sha256(&key.0, KEY_CHECK_LABEL);
    let mut out = b"v1:".to_vec();
    for b in mac {
        out.extend_from_slice(format!("{b:02x}").as_bytes());
    }
    out
}

/// When the key this launcher read is not the one the saved keys in `dir` were locked with (the key check value beside them is
/// another key's: the store's item was replaced, or a second key was made), the sidecar keeps its store closed and says so in its
/// own words (agentic_os/desktop_credentials.py `key_mismatch_words` / `KEY_LOST_NOTHING_SAVED`); these are the same words, for
/// the home (B8-01 W-N2). None when the check value is this key's, absent, empty or cannot be read: nothing is claimed then (the
/// sidecar's own reasons, such as a file other users can read, are said in its Model view). Never the key or its check value.
pub fn key_mismatch(dir: &Path, key: &MasterKey) -> Option<String> {
    let path = dir.join(KEY_CHECK_FILE);
    let md = std::fs::symlink_metadata(&path).ok()?;
    if !md.is_file() || md.len() > KEY_CHECK_MAX {
        return None;
    }
    let raw = std::fs::read(&path).ok()?;
    let found = raw.trim_ascii();
    if found.is_empty() || crate::capability::ct_eq(found, &key_check_value(key)) {
        return None;
    }
    if records_state(dir) == Records::Saved {
        return Some(format!(
            "The keys saved in this app were locked with a different key than the one {STORE_NAME} gave the app now, so they \
             cannot be opened. Nothing was changed. If {STORE_ITEM} was replaced or removed, restore it and start the app again."
        ));
    }
    Some(format!(
        "The key {STORE_NAME} gave the app is not the one its credential store was set up with, and no saved key is left in that \
         store, so nothing is lost by starting it again. Quit the app, move the folder {} away (or delete the file {KEY_CHECK_FILE} \
         in it), then start the app again: a new store is set up with the key from {STORE_NAME}.",
        dir.display()
    ))
}

fn marker_words(marked: &str, now: StoreKind, marker: &Path) -> String {
    let recovery = format!(
        "If that store is gone for good, remove {} and start the app again: keys saved before cannot be opened then, and must be \
         entered again.",
        marker.display()
    );
    match (marked, now) {
        ("secret-service", StoreKind::KeyFile) => format!(
            "The key that opens your saved keys is in your desktop keyring (Secret Service), and the keyring did not answer. \
             Unlock or open your keyring or password manager (for example GNOME Keyring or KeePassXC), then press Start & open in \
             the app's window again. Nothing was changed. {recovery}"
        ),
        ("key-file", _) => format!(
            "{KEY_FILE_GONE_LEAD} in the app's folder, and that file is missing. Nothing was \
             changed. {recovery}"
        ),
        (m, _) => format!(
            "{OTHER_STORE_LEAD} ({m}) than the one this start found. Nothing was \
             changed. {recovery}"
        ),
    }
}

/// The app's data directory with the marker and the lock, and the sidecar's records folder.
pub struct Place {
    pub marker: PathBuf,
    pub lock: PathBuf,
    pub records: Option<PathBuf>,
}

impl Place {
    pub fn new(data_dir: &Path, records: Option<PathBuf>) -> Self {
        Self { marker: data_dir.join(MARKER_FILE), lock: data_dir.join(LOCK_FILE), records }
    }

    /// Hold the cross-process lock until the returned file is dropped: two starts of the app (a double-click, autostart plus a
    /// manual start) obtain the key one after the other, so they never make two keys.
    pub fn lock(&self) -> Result<std::fs::File, String> {
        if let Some(dir) = self.lock.parent() {
            crate::opener::ensure_private_dir(dir).map_err(|e| format!("The app's folder could not be made private ({}).", e.kind()))?;
        }
        let f = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(&self.lock)
            .map_err(|e| format!("The credential key could not be locked ({}).", e.kind()))?;
        f.lock().map_err(|e| format!("The credential key could not be locked ({}).", e.kind()))?;
        Ok(f)
    }

    /// The store the key was established in, when one was.
    pub fn marked(&self) -> Result<Option<String>, String> {
        match std::fs::read_to_string(&self.marker) {
            Ok(s) => {
                let s = s.trim().to_string();
                if [StoreKind::MacosKeychain, StoreKind::WindowsCredentialManager, StoreKind::SecretService, StoreKind::KeyFile]
                    .iter()
                    .any(|k| k.as_str() == s)
                {
                    Ok(Some(s))
                } else {
                    Err(format!(
                        "The note of where the app's credential key is kept ({}) is not readable. Nothing was changed.",
                        self.marker.display()
                    ))
                }
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
            Err(e) => Err(format!("The note of where the app's credential key is kept could not be read ({}).", e.kind())),
        }
    }

    fn mark(&self, kind: StoreKind) -> Result<(), String> {
        if let Some(dir) = self.marker.parent() {
            crate::opener::ensure_private_dir(dir).map_err(|e| format!("The app's folder could not be made private ({}).", e.kind()))?;
        }
        let tmp = self.marker.with_extension("where.tmp");
        std::fs::write(&tmp, format!("{}\n", kind.as_str()))
            .and_then(|_| std::fs::rename(&tmp, &self.marker))
            .map_err(|e| format!("The note of where the app's credential key is kept could not be written ({}).", e.kind()))
    }

    /// What the records folder holds (the folder is unknown: assume saved credentials may exist).
    pub fn records(&self) -> Records {
        self.records.as_deref().map_or(Records::Saved, records_state)
    }

    /// The key from `item` of kind `kind`, under the rules: a marker that names another store stops the start; a new key is
    /// made only while no saved credentials exist; the marker is written once a key is established.
    pub fn establish(
        &self,
        kind: StoreKind,
        item: &dyn KeyItem,
        random: &mut dyn FnMut(&mut [u8]) -> Result<(), String>,
    ) -> Result<MasterKey, String> {
        let marked = self.marked()?;
        if let Some(m) = marked.as_deref() {
            if m != kind.as_str() {
                return Err(marker_words(m, kind, &self.marker));
            }
        }
        let records = self.records.clone();
        let key = obtain_checked(item, random, &|| {
            let state = self.records();
            if state == Records::None {
                Ok(())
            } else {
                Err(records_words(records.as_deref().unwrap_or(Path::new("the app's credentials folder")), state))
            }
        })?;
        if marked.is_none() {
            self.mark(kind)?;
        }
        Ok(key)
    }
}

/// The key of this computer's store for this build. `data_dir` is the app's per-user data directory (the marker, the lock,
/// and on Linux without a Secret Service the key file).
pub fn obtain_for_platform(data_dir: &Path) -> Result<(MasterKey, StoreKind), String> {
    obtain_at(data_dir, records_dir())
}

#[cfg(target_os = "macos")]
fn obtain_at(data_dir: &Path, records: Option<PathBuf>) -> Result<(MasterKey, StoreKind), String> {
    let place = Place::new(data_dir, records);
    let _held = place.lock()?;
    place.establish(StoreKind::MacosKeychain, &KeychainItem::new(service()), &mut os_random).map(|k| (k, StoreKind::MacosKeychain))
}

#[cfg(windows)]
fn obtain_at(data_dir: &Path, records: Option<PathBuf>) -> Result<(MasterKey, StoreKind), String> {
    let place = Place::new(data_dir, records);
    let _held = place.lock()?;
    place
        .establish(StoreKind::WindowsCredentialManager, &CredentialManagerItem::new(&service()), &mut os_random)
        .map(|k| (k, StoreKind::WindowsCredentialManager))
}

#[cfg(target_os = "linux")]
fn obtain_at(data_dir: &Path, records: Option<PathBuf>) -> Result<(MasterKey, StoreKind), String> {
    let place = Place::new(data_dir, records);
    let _held = place.lock()?;
    let file = KeyFileItem::new(data_dir.join(KEY_FILE));
    file.recover_empty(place.records())?;
    linux_choose(&place, &file, || secret_service::SecretServiceItem::connect(&service()), &mut os_random)
}

/// Linux: the key file once it exists (the keys it protects stay readable), else the Secret Service, else (no service at all)
/// a new key file; each under the marker and records rules of `Place::establish`.
#[cfg_attr(not(target_os = "linux"), allow(dead_code))]
pub fn linux_choose<I: KeyItem>(
    place: &Place,
    file: &KeyFileItem,
    connect: impl FnOnce() -> Result<Option<I>, String>,
    random: &mut dyn FnMut(&mut [u8]) -> Result<(), String>,
) -> Result<(MasterKey, StoreKind), String> {
    if file.exists() {
        return place.establish(StoreKind::KeyFile, file, random).map(|k| (k, StoreKind::KeyFile));
    }
    if place.marked()?.as_deref() == Some(StoreKind::KeyFile.as_str()) {
        // the file was the store and is gone: never move to another store on our own
        return Err(marker_words("key-file", StoreKind::SecretService, &place.marker));
    }
    match connect()? {
        Some(item) => place.establish(StoreKind::SecretService, &item, random).map(|k| (k, StoreKind::SecretService)),
        None => place.establish(StoreKind::KeyFile, file, random).map(|k| (k, StoreKind::KeyFile)),
    }
}

#[cfg(not(any(target_os = "macos", windows, target_os = "linux")))]
fn obtain_at(data_dir: &Path, records: Option<PathBuf>) -> Result<(MasterKey, StoreKind), String> {
    let place = Place::new(data_dir, records);
    let _held = place.lock()?;
    place.establish(StoreKind::KeyFile, &KeyFileItem::new(data_dir.join(KEY_FILE)), &mut os_random).map(|k| (k, StoreKind::KeyFile))
}

// ── The key file (Linux without a Secret Service; compiled everywhere for its tests) ────────────────────────────

/// The master key as 32 raw bytes in a file: 0600, in a 0700 directory owned by this user. A file that others may read, a
/// symlink or anything but a regular file is refused, never used or replaced.
#[cfg_attr(not(target_os = "linux"), allow(dead_code))]
pub struct KeyFileItem {
    path: PathBuf,
}

#[cfg_attr(not(target_os = "linux"), allow(dead_code))]
impl KeyFileItem {
    pub fn new(path: PathBuf) -> Self {
        Self { path }
    }

    /// Whether something exists at the path (a broken or foreign one is then refused by `read`, never replaced).
    pub fn exists(&self) -> bool {
        std::fs::symlink_metadata(&self.path).is_ok()
    }

    /// An EMPTY key file of this user (left by a start that stopped while making it, before the file was made by linking a
    /// complete one) is removed so that a key can be made, but only when no saved credentials exist; otherwise the start stops.
    pub fn recover_empty(&self, records: Records) -> Result<(), String> {
        let Ok(md) = std::fs::symlink_metadata(&self.path) else { return Ok(()) };
        if !md.is_file() || md.len() != 0 {
            return Ok(());
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            if md.uid() != unsafe { libc::geteuid() } {
                return Ok(()); // a foreign file is refused by `read`, never removed
            }
        }
        match records {
            Records::None => {}
            Records::CheckOnly => {
                return Err(format!(
                    "The credential key file {} is empty, and the app's credentials folder was set up with an earlier key. It \
                     holds no saved keys, so nothing is lost by starting again. Nothing was changed. To start again: quit the \
                     app, move that file and the app's credentials folder away, then start the app again.",
                    self.path.display()
                ))
            }
            Records::Saved => {
                return Err(format!(
                    "The credential key file {} is empty, and saved keys exist that only the lost key opened. Nothing was \
                     changed. To start again without them (the model keys and app connection keys saved there must then be \
                     entered again): quit the app, move that file and the app's credentials folder away, then start the app \
                     again.",
                    self.path.display()
                ))
            }
        }
        std::fs::remove_file(&self.path).map_err(|e| format!("The empty credential key file could not be removed ({}).", e.kind()))
    }

    fn open_no_follow(&self) -> std::io::Result<std::fs::File> {
        let mut opts = std::fs::OpenOptions::new();
        opts.read(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            opts.custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC);
        }
        opts.open(&self.path)
    }
}

impl KeyItem for KeyFileItem {
    fn read(&self) -> Result<Option<Secret>, String> {
        let f = match self.open_no_follow() {
            Ok(f) => f,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
            #[cfg(unix)]
            Err(e) if e.raw_os_error() == Some(libc::ELOOP) => {
                return Err("The credential key file is not a plain file, so it is not used.".to_string())
            }
            Err(e) => return Err(format!("The credential key file could not be read ({}).", e.kind())),
        };
        // the checks are made on what was opened, not on the name (which could be swapped in between)
        let md = f.metadata().map_err(|e| format!("The credential key file could not be read ({}).", e.kind()))?;
        if !md.is_file() {
            return Err("The credential key file is not a plain file, so it is not used.".to_string());
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            if md.mode() & 0o077 != 0 || md.uid() != unsafe { libc::geteuid() } {
                return Err("The credential key file may be read by others, so it is not used. Nothing was changed.".to_string());
            }
        }
        use std::io::Read;
        let mut buf = Secret::new(Vec::with_capacity(KEY_LEN + 1));
        f.take(KEY_LEN as u64 + 1)
            .read_to_end(&mut buf.0)
            .map_err(|e| format!("The credential key file could not be read ({}).", e.kind()))?;
        Ok(Some(buf))
    }

    fn create(&self, data: &[u8]) -> Result<bool, String> {
        let dir = self.path.parent().ok_or_else(|| "The credential key file has no folder.".to_string())?;
        crate::opener::ensure_private_dir(dir).map_err(|e| format!("The credential key's folder could not be made private ({}).", e.kind()))?;
        // a complete file is written under a temporary name and then linked to the key file's name (which fails when that name
        // exists): a start that stops half way never leaves a short key file, and an existing key file is never replaced
        let mut rnd = [0u8; 8];
        getrandom::fill(&mut rnd).map_err(|e| format!("The system gave no random bytes ({e})."))?;
        let tmp = dir.join(format!("{KEY_FILE}.{}.tmp", rnd.iter().map(|b| format!("{b:02x}")).collect::<String>()));
        write_new_private(&tmp, data)?;
        let linked = std::fs::hard_link(&tmp, &self.path);
        let _ = std::fs::remove_file(&tmp);
        match linked {
            Ok(()) => Ok(true),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => Ok(false),
            Err(e) if e.kind() == std::io::ErrorKind::Unsupported || e.raw_os_error() == Some(PERM_LINK) => {
                // a file system without hard links: create the name directly (never replacing one)
                match write_new_private(&self.path, data) {
                    Ok(()) => Ok(true),
                    Err(_) if self.exists() => Ok(false),
                    Err(e) => Err(e),
                }
            }
            Err(e) => Err(format!("The credential key file could not be created ({}).", e.kind())),
        }
    }
}

/// EPERM: what link(2) answers on file systems that do not support hard links (for example FAT).
#[cfg(unix)]
const PERM_LINK: i32 = libc::EPERM;
#[cfg(not(unix))]
const PERM_LINK: i32 = -1;

/// Create `path` (never replacing anything), mode 0600, with `data`, synced; removed again when the write fails.
fn write_new_private(path: &Path, data: &[u8]) -> Result<(), String> {
    let mut opts = std::fs::OpenOptions::new();
    opts.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600).custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC);
    }
    let mut f = opts.open(path).map_err(|e| format!("The credential key file could not be created ({}).", e.kind()))?;
    use std::io::Write;
    if let Err(e) = f.write_all(data).and_then(|_| f.sync_all()) {
        drop(f);
        let _ = std::fs::remove_file(path);
        return Err(format!("The credential key file could not be written ({}).", e.kind()));
    }
    Ok(())
}

// ── macOS: the Keychain item (both flavours) ─────────────────────────────────────────────────────────────────

#[cfg(target_os = "macos")]
pub use keychain::KeychainItem;

#[cfg(target_os = "macos")]
mod keychain {
    use super::{KeyItem, Secret, ACCOUNT, LABEL};
    use core_foundation::base::{CFType, CFTypeRef, TCFType};
    use core_foundation::boolean::CFBoolean;
    use core_foundation::data::CFData;
    use core_foundation::dictionary::CFDictionary;
    use core_foundation::string::{CFString, CFStringRef};
    use std::ptr;

    #[allow(non_upper_case_globals)]
    #[link(name = "Security", kind = "framework")]
    extern "C" {
        static kSecClass: CFStringRef;
        static kSecClassGenericPassword: CFStringRef;
        static kSecAttrService: CFStringRef;
        static kSecAttrAccount: CFStringRef;
        static kSecAttrLabel: CFStringRef;
        static kSecAttrAccessible: CFStringRef;
        static kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly: CFStringRef;
        static kSecUseDataProtectionKeychain: CFStringRef;
        static kSecReturnData: CFStringRef;
        static kSecMatchLimit: CFStringRef;
        static kSecMatchLimitOne: CFStringRef;
        static kSecValueData: CFStringRef;
        fn SecItemCopyMatching(query: core_foundation::dictionary::CFDictionaryRef, result: *mut CFTypeRef) -> i32;
        fn SecItemAdd(attributes: core_foundation::dictionary::CFDictionaryRef, result: *mut CFTypeRef) -> i32;
        #[cfg(test)]
        fn SecItemDelete(query: core_foundation::dictionary::CFDictionaryRef) -> i32;
    }

    const ERR_SUCCESS: i32 = 0;
    const ERR_ITEM_NOT_FOUND: i32 = -25300;
    const ERR_DUPLICATE_ITEM: i32 = -25299;
    const ERR_INTERACTION_NOT_ALLOWED: i32 = -25308;
    const ERR_MISSING_ENTITLEMENT: i32 = super::SEC_MISSING_ENTITLEMENT;
    const ERR_AUTH_FAILED: i32 = -25293;
    const ERR_USER_CANCELED: i32 = -128;

    fn words(status: i32) -> String {
        match status {
            ERR_INTERACTION_NOT_ALLOWED => "the Keychain is locked".to_string(),
            ERR_MISSING_ENTITLEMENT => "this copy of the app may not use the Keychain".to_string(),
            ERR_AUTH_FAILED => "the Keychain refused this copy of the app access to the item".to_string(),
            // macOS answers a Deny with the same status as a Cancel, so both are named (B8-01 F6)
            ERR_USER_CANCELED => "the Keychain prompt was cancelled or denied".to_string(),
            s => format!("Keychain error {s}"),
        }
    }

    /// The app's own generic-password item. The data protection keychain (the one Apple recommends; the Store build's
    /// application identifier gives it its own access group) is used first. A build without that entitlement (the
    /// Developer ID build, an ad hoc test build) gets errSecMissingEntitlement there and uses the login keychain instead,
    /// where the item belongs to this app's code signature; its reads ask the login keychain whenever the data protection
    /// keychain has no item (macOS 27 says "not found" there, not errSecMissingEntitlement).
    pub struct KeychainItem {
        service: String,
    }

    impl KeychainItem {
        pub fn new(service: String) -> Self {
            Self { service }
        }
    }

    fn key(k: CFStringRef) -> CFString {
        // SAFETY: the Security framework's constant keys are valid, immortal CFStrings.
        unsafe { CFString::wrap_under_get_rule(k) }
    }

    fn base(service: &str, data_protection: bool) -> Vec<(CFString, CFType)> {
        let mut v: Vec<(CFString, CFType)> = vec![
            (key(unsafe { kSecClass }), key(unsafe { kSecClassGenericPassword }).as_CFType()),
            (key(unsafe { kSecAttrService }), CFString::new(service).as_CFType()),
            (key(unsafe { kSecAttrAccount }), CFString::new(ACCOUNT).as_CFType()),
        ];
        if data_protection {
            v.push((key(unsafe { kSecUseDataProtectionKeychain }), CFBoolean::true_value().as_CFType()));
        }
        v
    }

    fn copy(service: &str, data_protection: bool) -> Result<Option<Secret>, i32> {
        let mut q = base(service, data_protection);
        q.push((key(unsafe { kSecReturnData }), CFBoolean::true_value().as_CFType()));
        q.push((key(unsafe { kSecMatchLimit }), key(unsafe { kSecMatchLimitOne }).as_CFType()));
        let dict = CFDictionary::from_CFType_pairs(&q);
        let mut out: CFTypeRef = ptr::null();
        // SAFETY: a valid dictionary and out-pointer; on success `out` is a +1 CFData we take ownership of.
        let status = unsafe { SecItemCopyMatching(dict.as_concrete_TypeRef(), &mut out) };
        match status {
            ERR_SUCCESS if !out.is_null() => {
                // SAFETY: kSecReturnData with kSecMatchLimitOne returns one CFData (create rule: we own it).
                let data = unsafe { CFData::wrap_under_create_rule(out as _) };
                // our copy is zeroed when dropped; CFData's own buffer is immutable and released (not zeroed) by CoreFoundation
                Ok(Some(Secret::new(data.bytes().to_vec())))
            }
            ERR_ITEM_NOT_FOUND => Ok(None),
            s => Err(s),
        }
    }

    fn add(service: &str, data_protection: bool, bytes: &[u8]) -> Result<bool, i32> {
        let mut a = base(service, data_protection);
        a.push((key(unsafe { kSecAttrLabel }), CFString::new(LABEL).as_CFType()));
        a.push((key(unsafe { kSecValueData }), CFData::from_buffer(bytes).as_CFType()));
        if data_protection {
            // readable after the first unlock since boot, on this Mac only: never synced, never restored onto another Mac
            a.push((key(unsafe { kSecAttrAccessible }), key(unsafe { kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly }).as_CFType()));
        }
        let dict = CFDictionary::from_CFType_pairs(&a);
        // SAFETY: a valid dictionary; no result is asked for.
        match unsafe { SecItemAdd(dict.as_concrete_TypeRef(), ptr::null_mut()) } {
            ERR_SUCCESS => Ok(true),
            ERR_DUPLICATE_ITEM => Ok(false),
            s => Err(s),
        }
    }

    impl KeyItem for KeychainItem {
        fn read(&self) -> Result<Option<Secret>, String> {
            // see keychain_read_order: the build without the entitlement finds its item in the login keychain
            super::keychain_read_order(copy(&self.service, true), || copy(&self.service, false), cfg!(feature = "mas"))
                .map_err(|s| format!("The credential key could not be read ({}).", words(s)))
        }

        fn create(&self, data: &[u8]) -> Result<bool, String> {
            match add(&self.service, true, data) {
                Ok(v) => Ok(v),
                Err(ERR_MISSING_ENTITLEMENT) => add(&self.service, false, data).map_err(words),
                Err(s) => Err(words(s)),
            }
            .map_err(|w| format!("The credential key could not be saved ({w})."))
        }
    }

    /// Tests only: remove a SCRATCH item (the smoke test's own clean-up; never one of the app's real items).
    #[cfg(test)]
    pub fn delete_scratch(service: &str) -> i32 {
        assert!(!service.starts_with("io.redevops.agentic-apps"), "never a real item");
        let mut last = ERR_ITEM_NOT_FOUND;
        for dp in [true, false] {
            let dict = CFDictionary::from_CFType_pairs(&base(service, dp));
            // SAFETY: a valid query dictionary.
            let s = unsafe { SecItemDelete(dict.as_concrete_TypeRef()) };
            if s == ERR_SUCCESS {
                last = s;
            }
        }
        last
    }
}

// ── Windows: a generic credential in Credential Manager ─────────────────────────────────────────────────────

#[cfg(windows)]
pub use credman::CredentialManagerItem;

#[cfg(windows)]
mod credman {
    use super::{KeyItem, Secret, ACCOUNT, LABEL};
    use windows_sys::Win32::Foundation::{GetLastError, ERROR_NOT_FOUND};
    use windows_sys::Win32::Security::Credentials::{
        CredFree, CredReadW, CredWriteW, CREDENTIALW, CRED_PERSIST_LOCAL_MACHINE, CRED_TYPE_GENERIC,
    };

    fn wide(s: &str) -> Vec<u16> {
        s.encode_utf16().chain(std::iter::once(0)).collect()
    }

    /// The generic credential `<service>/credential-store-master-key-v1` of the signed-in user. Windows keeps its blob
    /// encrypted for that user (DPAPI).
    pub struct CredentialManagerItem {
        target: Vec<u16>,
    }

    impl CredentialManagerItem {
        pub fn new(service: &str) -> Self {
            Self { target: wide(&super::credential_target(service)) }
        }
    }

    impl KeyItem for CredentialManagerItem {
        fn read(&self) -> Result<Option<Secret>, String> {
            let mut cred: *mut CREDENTIALW = std::ptr::null_mut();
            // SAFETY: a NUL-terminated target and a valid out-pointer; on success the buffer is freed with CredFree below.
            let ok = unsafe { CredReadW(self.target.as_ptr(), CRED_TYPE_GENERIC, 0, &mut cred) };
            if ok == 0 {
                // SAFETY: reads the calling thread's last error.
                let err = unsafe { GetLastError() };
                return if err == ERROR_NOT_FOUND {
                    Ok(None)
                } else {
                    Err(format!("The credential key could not be read (Credential Manager error {err})."))
                };
            }
            // SAFETY: CredReadW succeeded, so `cred` points at a CREDENTIALW whose blob has CredentialBlobSize bytes.
            let data = unsafe {
                let c = &*cred;
                let bytes = if c.CredentialBlob.is_null() {
                    Secret::new(Vec::new())
                } else {
                    let blob = std::slice::from_raw_parts_mut(c.CredentialBlob, c.CredentialBlobSize as usize);
                    let copy = Secret::new(blob.to_vec());
                    super::zero_bytes(blob); // the buffer is ours until CredFree: zero it first
                    copy
                };
                CredFree(cred as *const core::ffi::c_void);
                bytes
            };
            Ok(Some(data))
        }

        fn create(&self, data: &[u8]) -> Result<bool, String> {
            // CredWriteW replaces an existing credential: look first, so that a key another start wrote is never replaced. Two
            // starts of the app cannot both get here (the caller holds the cross-process lock), and the caller reads back.
            if self.read()?.is_some() {
                return Ok(false);
            }
            let mut blob = data.to_vec();
            let mut target = self.target.clone();
            let mut user = wide(ACCOUNT);
            let mut comment = wide(LABEL);
            let cred = CREDENTIALW {
                Type: CRED_TYPE_GENERIC,
                TargetName: target.as_mut_ptr(),
                Comment: comment.as_mut_ptr(),
                CredentialBlobSize: blob.len() as u32,
                CredentialBlob: blob.as_mut_ptr(),
                Persist: CRED_PERSIST_LOCAL_MACHINE,
                UserName: user.as_mut_ptr(),
                ..Default::default()
            };
            // SAFETY: every pointer in `cred` is valid for the duration of the call.
            let ok = unsafe { CredWriteW(&cred, 0) };
            super::zero_bytes(&mut blob);
            if ok == 0 {
                // SAFETY: reads the calling thread's last error.
                let err = unsafe { GetLastError() };
                return Err(format!("The credential key could not be saved (Credential Manager error {err})."));
            }
            Ok(true)
        }
    }
}

/// More than one keyring item with the app's attributes (two first starts, or a copy): which one opens the saved keys cannot be
/// told, so nothing is chosen.
#[cfg_attr(not(target_os = "linux"), allow(dead_code))]
pub fn one_item_at_most(n: usize) -> Result<(), String> {
    if n > 1 {
        return Err(format!(
            "Your keyring holds {n} items named \"{LABEL}\", so the app cannot tell which one opens your saved keys. Nothing was \
             changed. Keep the oldest one (your keyring's app, for example Passwords and Keys, shows when each was made), remove \
             the others, then start the app again."
        ));
    }
    Ok(())
}

/// The Windows Credential Manager target name of an item: `<service>/<account>`.
#[cfg_attr(not(windows), allow(dead_code))]
pub fn credential_target(service: &str) -> String {
    format!("{service}/{ACCOUNT}")
}

/// The Secret Service attributes that name an item: `{application: <service without ".credentials">, purpose: <account>}`.
#[cfg_attr(not(target_os = "linux"), allow(dead_code))]
pub fn secret_service_attributes(service: &str) -> [(&'static str, String); 2] {
    let app = service.strip_suffix(".credentials").unwrap_or(service).to_string();
    [("application", app), ("purpose", ACCOUNT.to_string())]
}

// ── Linux: the Secret Service (org.freedesktop.secrets) ─────────────────────────────────────────────────────

#[cfg(target_os = "linux")]
mod secret_service {
    use super::{KeyItem, Secret, LABEL};
    use dbus::arg::{RefArg, Variant};
    use dbus::blocking::LocalConnection;
    use dbus::message::MatchRule;
    use dbus::Path as DPath;
    use std::cell::Cell;
    use std::collections::HashMap;
    use std::rc::Rc;
    use std::time::{Duration, Instant};

    const DEST: &str = "org.freedesktop.secrets";
    const SERVICE_PATH: &str = "/org/freedesktop/secrets";
    const IFACE_SERVICE: &str = "org.freedesktop.Secret.Service";
    const IFACE_COLLECTION: &str = "org.freedesktop.Secret.Collection";
    const IFACE_ITEM: &str = "org.freedesktop.Secret.Item";
    const IFACE_PROMPT: &str = "org.freedesktop.Secret.Prompt";
    /// One call (a service that is being started by D-Bus activation needs a few seconds).
    const CALL: Duration = Duration::from_secs(10);
    /// How long the person has to answer an unlock prompt of their keyring.
    const PROMPT_WAIT: Duration = Duration::from_secs(120);

    type SecretTuple = (DPath<'static>, Vec<u8>, Vec<u8>, String);

    /// The app's item in the person's default keyring, over a "plain" session (the bytes travel on the local session bus,
    /// which only this user's processes can reach, as libsecret's own plain sessions do).
    pub struct SecretServiceItem {
        conn: LocalConnection,
        session: DPath<'static>,
        attributes: HashMap<String, String>,
    }

    /// Whether a D-Bus error means "there is no Secret Service here" (fall back to the key file), as opposed to a Secret
    /// Service that answered with a problem (an error: never a silent second key).
    fn absent(e: &dbus::Error) -> bool {
        matches!(
            e.name(),
            Some(
                "org.freedesktop.DBus.Error.ServiceUnknown"
                    | "org.freedesktop.DBus.Error.NameHasNoOwner"
                    | "org.freedesktop.DBus.Error.AccessDenied"
                    | "org.freedesktop.DBus.Error.Spawn.ServiceNotFound"
                    | "org.freedesktop.DBus.Error.Spawn.ChildExited"
                    | "org.freedesktop.DBus.Error.Spawn.ExecFailed"
                    | "org.freedesktop.DBus.Error.Spawn.FileInvalid"
                    | "org.freedesktop.DBus.Error.Spawn.PermissionsInvalid"
            )
        )
    }

    fn words(what: &str, e: &dbus::Error) -> String {
        format!("The credential key could not be {what} in your keyring ({}).", e.name().unwrap_or("no answer"))
    }

    fn root() -> DPath<'static> {
        DPath::new("/").expect("the root object path is valid")
    }

    impl SecretServiceItem {
        /// The item handle, or None when no Secret Service is reachable on the session bus.
        pub fn connect(service: &str) -> Result<Option<Self>, String> {
            let conn = match LocalConnection::new_session() {
                Ok(c) => c,
                Err(_) => return Ok(None),
            };
            let opened: Result<(Variant<Box<dyn RefArg>>, DPath<'static>), dbus::Error> =
                conn.with_proxy(DEST, SERVICE_PATH, CALL).method_call(IFACE_SERVICE, "OpenSession", ("plain", Variant("")));
            let session = match opened {
                Ok((_, session)) => session,
                Err(e) if absent(&e) => return Ok(None),
                Err(e) => return Err(words("opened", &e)),
            };
            let attributes = super::secret_service_attributes(service).iter().map(|(k, v)| (k.to_string(), v.clone())).collect();
            Ok(Some(Self { conn, session, attributes }))
        }

        fn search(&self) -> Result<(Vec<DPath<'static>>, Vec<DPath<'static>>), String> {
            self.conn
                .with_proxy(DEST, SERVICE_PATH, CALL)
                .method_call(IFACE_SERVICE, "SearchItems", (self.attributes.clone(),))
                .map_err(|e| words("found", &e))
        }

        /// Show the keyring's own prompt and wait (bounded) for the person to answer it.
        fn prompt(&self, path: DPath<'static>) -> Result<(), String> {
            if path == root() {
                return Ok(());
            }
            let done: Rc<Cell<Option<bool>>> = Rc::new(Cell::new(None));
            let seen = done.clone();
            let rule = MatchRule::new_signal(IFACE_PROMPT, "Completed").with_path(path.clone());
            let token = self
                .conn
                .add_match(rule, move |(dismissed,): (bool,), _, _| {
                    seen.set(Some(dismissed));
                    false
                })
                .map_err(|e| words("unlocked", &e))?;
            let shown: Result<(), dbus::Error> = self.conn.with_proxy(DEST, path, CALL).method_call(IFACE_PROMPT, "Prompt", ("",));
            if let Err(e) = shown {
                let _ = self.conn.remove_match(token);
                return Err(words("unlocked", &e));
            }
            let until = Instant::now() + PROMPT_WAIT;
            while done.get().is_none() && Instant::now() < until {
                let _ = self.conn.process(Duration::from_millis(500));
            }
            let _ = self.conn.remove_match(token);
            match done.get() {
                Some(false) => Ok(()),
                Some(true) => Err("Your keyring stayed locked (the prompt was dismissed), so saved keys cannot be opened.".to_string()),
                None => Err("Your keyring did not answer in time, so saved keys cannot be opened.".to_string()),
            }
        }

        fn unlock(&self, objects: Vec<DPath<'static>>) -> Result<(), String> {
            let (_unlocked, prompt): (Vec<DPath<'static>>, DPath<'static>) = self
                .conn
                .with_proxy(DEST, SERVICE_PATH, CALL)
                .method_call(IFACE_SERVICE, "Unlock", (objects,))
                .map_err(|e| words("unlocked", &e))?;
            self.prompt(prompt)
        }
    }

    impl KeyItem for SecretServiceItem {
        fn read(&self) -> Result<Option<Secret>, String> {
            let (unlocked, locked) = self.search()?;
            super::one_item_at_most(unlocked.len() + locked.len())?;
            let item = match (unlocked.into_iter().next(), locked.into_iter().next()) {
                (Some(i), _) => i,
                (None, Some(i)) => {
                    self.unlock(vec![i.clone()])?;
                    i
                }
                (None, None) => return Ok(None),
            };
            let (secret,): (SecretTuple,) = self
                .conn
                .with_proxy(DEST, item, CALL)
                .method_call(IFACE_ITEM, "GetSecret", (self.session.clone(),))
                .map_err(|e| words("read", &e))?;
            // our copy is zeroed when dropped; the D-Bus message buffers are not ours to zero
            Ok(Some(Secret::new(secret.2)))
        }

        fn create(&self, data: &[u8]) -> Result<bool, String> {
            let (unlocked, locked) = self.search()?;
            if !unlocked.is_empty() || !locked.is_empty() {
                return Ok(false);
            }
            let (collection,): (DPath<'static>,) = self
                .conn
                .with_proxy(DEST, SERVICE_PATH, CALL)
                .method_call(IFACE_SERVICE, "ReadAlias", ("default",))
                .map_err(|e| words("saved", &e))?;
            if collection == root() {
                return Err("Your desktop has no default keyring, so the credential key could not be saved.".to_string());
            }
            self.unlock(vec![collection.clone()])?;
            let mut props: HashMap<String, Variant<Box<dyn RefArg>>> = HashMap::new();
            props.insert("org.freedesktop.Secret.Item.Label".to_string(), Variant(Box::new(LABEL.to_string())));
            props.insert("org.freedesktop.Secret.Item.Attributes".to_string(), Variant(Box::new(self.attributes.clone())));
            let secret: SecretTuple = (self.session.clone(), Vec::new(), data.to_vec(), "application/octet-stream".to_string());
            let (item, prompt): (DPath<'static>, DPath<'static>) = self
                .conn
                .with_proxy(DEST, collection, CALL)
                .method_call(IFACE_COLLECTION, "CreateItem", (props, secret, false))
                .map_err(|e| words("saved", &e))?;
            if item == root() {
                self.prompt(prompt)?;
            }
            // CreateItem(replace=false) may ADD a second item instead of failing: the caller reads back, and `read` refuses more
            // than one
            Ok(true)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::RefCell;

    /// An in-memory item. `taken_by_other` simulates another start creating the item between our read and our create.
    #[derive(Default)]
    struct Fake {
        data: RefCell<Option<Vec<u8>>>,
        reads: RefCell<usize>,
        creates: RefCell<usize>,
        taken_by_other: Option<Vec<u8>>,
        fail_read: bool,
    }

    impl KeyItem for Fake {
        fn read(&self) -> Result<Option<Secret>, String> {
            *self.reads.borrow_mut() += 1;
            if self.fail_read {
                return Err("The credential key could not be read (the Keychain is locked).".to_string());
            }
            Ok(self.data.borrow().clone().map(Secret::new))
        }
        fn create(&self, data: &[u8]) -> Result<bool, String> {
            *self.creates.borrow_mut() += 1;
            if let Some(other) = &self.taken_by_other {
                *self.data.borrow_mut() = Some(other.clone());
                return Ok(false);
            }
            if self.data.borrow().is_some() {
                return Ok(false);
            }
            *self.data.borrow_mut() = Some(data.to_vec());
            Ok(true)
        }
    }

    fn counter() -> impl FnMut(&mut [u8]) -> Result<(), String> {
        let mut n = 0u8;
        move |buf: &mut [u8]| {
            for b in buf.iter_mut() {
                n = n.wrapping_add(1);
                *b = n;
            }
            Ok(())
        }
    }

    fn tmp_dir(tag: &str) -> PathBuf {
        let mut b = [0u8; 8];
        getrandom::fill(&mut b).unwrap();
        let d = std::env::temp_dir().join(format!("rdo-credkey-{tag}-{}", b.iter().map(|x| format!("{x:02x}")).collect::<String>()));
        std::fs::create_dir_all(&d).unwrap();
        d
    }

    #[test]
    fn the_first_start_creates_the_key_and_later_starts_read_the_same_one() {
        let item = Fake::default();
        let k1 = obtain(&item, &mut counter()).unwrap();
        assert_eq!(*item.creates.borrow(), 1);
        assert_eq!(item.data.borrow().as_deref(), Some(&k1.0[..]));
        let k2 = obtain(&item, &mut |_b: &mut [u8]| panic!("no new key once one exists")).unwrap();
        assert_eq!(k1.0, k2.0);
        assert_eq!(*item.creates.borrow(), 1);
    }

    #[test]
    fn a_key_another_start_created_first_is_the_one_used() {
        let other = vec![7u8; KEY_LEN];
        let item = Fake { taken_by_other: Some(other.clone()), ..Default::default() };
        let k = obtain(&item, &mut counter()).unwrap();
        assert_eq!(k.0.to_vec(), other);
    }

    #[test]
    fn an_unusable_item_is_never_overwritten_and_a_failed_read_creates_nothing() {
        let item = Fake { data: RefCell::new(Some(vec![1u8; 16])), ..Default::default() };
        assert!(obtain(&item, &mut counter()).unwrap_err().contains("not usable"));
        assert_eq!(*item.creates.borrow(), 0);
        assert_eq!(item.data.borrow().as_deref(), Some(&[1u8; 16][..]));
        let locked = Fake { fail_read: true, ..Default::default() };
        assert!(obtain(&locked, &mut counter()).unwrap_err().contains("locked"));
        assert_eq!(*locked.creates.borrow(), 0);
        let empty = Fake::default();
        assert!(obtain(&empty, &mut |b: &mut [u8]| { b.fill(0); Ok(()) }).is_err(), "an all-zero key is refused");
        assert_eq!(*empty.creates.borrow(), 0);
    }

    #[test]
    fn the_record_is_one_json_line_with_the_store_kind_and_the_key_is_never_debug_printed() {
        let k = MasterKey([0xfb; KEY_LEN]);
        for kind in [StoreKind::MacosKeychain, StoreKind::WindowsCredentialManager, StoreKind::SecretService, StoreKind::KeyFile] {
            let line = k.record_line(kind).to_string();
            assert!(line.ends_with('\n') && line.matches('\n').count() == 1);
            let v: serde_json::Value = serde_json::from_str(line.trim_end()).unwrap();
            let obj = v.as_object().unwrap();
            assert_eq!(obj.len(), 2);
            assert_eq!(obj[STORE_KEY], kind.as_str());
            let enc = obj[RECORD_KEY].as_str().unwrap();
            assert_eq!(crate::capability::b64url_decode(enc).unwrap(), vec![0xfb; KEY_LEN]);
            assert!(!enc.contains('=') && !enc.contains('+') && !enc.contains('/'));
        }
        assert_eq!(
            [StoreKind::MacosKeychain, StoreKind::WindowsCredentialManager, StoreKind::SecretService, StoreKind::KeyFile].map(StoreKind::as_str),
            ["macos-keychain", "windows-credential-manager", "secret-service", "key-file"]
        );
        assert_eq!(format!("{k:?}"), "MasterKey(..)");
    }

    #[test]
    fn the_cache_reads_the_item_once_per_run() {
        let item = Fake::default();
        let cache = Cache::default();
        let (a, ka) = cache.get_or_obtain(&item, StoreKind::KeyFile).unwrap();
        let (b, kb) = cache.get_or_obtain(&item, StoreKind::SecretService).unwrap();
        assert_eq!(a.0, b.0);
        assert_eq!((ka, kb), (StoreKind::KeyFile, StoreKind::KeyFile), "the first answer stays for the run");
        assert_eq!(*item.reads.borrow(), 2, "one read, one read-back after the create; the second call reads nothing");
    }

    #[test]
    fn each_build_has_its_own_item_and_a_scratch_name_is_honoured_only_in_a_debug_build() {
        assert_eq!(item_service(true, false, None), MAS_SERVICE);
        assert_eq!(item_service(false, false, None), DEFAULT_SERVICE);
        assert_ne!(MAS_SERVICE, DEFAULT_SERVICE, "the two builds never share a key");
        assert_eq!(item_service(false, false, Some("io.redevops.isuite-b-scratch.1")), DEFAULT_SERVICE, "release builds ignore it");
        assert_eq!(item_service(false, true, Some("io.redevops.isuite-b-scratch.1")), "io.redevops.isuite-b-scratch.1");
        assert_eq!(item_service(true, true, Some(" io.redevops.isuite-b-scratch.2 ")), "io.redevops.isuite-b-scratch.2");
        let long = "x".repeat(129);
        for real_or_bad in [MAS_SERVICE, DEFAULT_SERVICE, "io.redevops.agentic-apps.other", "", "a b", "x/../y", long.as_str()] {
            assert_eq!(item_service(false, true, Some(real_or_bad)), DEFAULT_SERVICE, "{real_or_bad:?}");
        }
        assert_eq!(credential_target(DEFAULT_SERVICE), "io.redevops.agentic-apps.r0prime.credentials/credential-store-master-key-v1");
        let attrs = secret_service_attributes(DEFAULT_SERVICE);
        assert_eq!(attrs[0], ("application", "io.redevops.agentic-apps.r0prime".to_string()));
        assert_eq!(attrs[1], ("purpose", ACCOUNT.to_string()));
    }

    #[test]
    fn the_key_file_is_private_created_once_and_never_replaced() {
        let dir = tmp_dir("file").join("app");
        let item = KeyFileItem::new(dir.join(KEY_FILE));
        assert!(!item.exists());
        assert!(item.read().unwrap().is_none());
        let k1 = obtain(&item, &mut counter()).unwrap();
        assert!(item.exists());
        assert!(std::fs::read_dir(&dir).unwrap().all(|e| !e.unwrap().file_name().to_string_lossy().ends_with(".tmp")), "no temp file is left");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(std::fs::metadata(dir.join(KEY_FILE)).unwrap().permissions().mode() & 0o777, 0o600);
            assert_eq!(std::fs::metadata(&dir).unwrap().permissions().mode() & 0o777, 0o700);
        }
        let k2 = obtain(&item, &mut |_b: &mut [u8]| panic!("no new key once one exists")).unwrap();
        assert_eq!(k1.0, k2.0);
        assert!(!item.create(&[3u8; KEY_LEN]).unwrap(), "an existing file is never replaced");
        assert_eq!(item.read().unwrap().unwrap().to_vec(), k1.0.to_vec());
        let _ = std::fs::remove_dir_all(dir.parent().unwrap());
    }

    #[cfg(unix)]
    #[test]
    fn a_key_file_others_may_read_or_a_symlink_is_refused_and_left_alone() {
        use std::os::unix::fs::PermissionsExt;
        let dir = tmp_dir("open");
        let path = dir.join(KEY_FILE);
        std::fs::write(&path, [5u8; KEY_LEN]).unwrap();
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o644)).unwrap();
        let item = KeyFileItem::new(path.clone());
        assert!(obtain(&item, &mut counter()).unwrap_err().contains("read by others"));
        assert_eq!(std::fs::read(&path).unwrap(), vec![5u8; KEY_LEN], "nothing was changed");
        let link = dir.join("linked-key");
        std::os::unix::fs::symlink(&path, &link).unwrap();
        assert!(KeyFileItem::new(link).read().unwrap_err().contains("not a plain file"));
        let short = dir.join("short");
        std::fs::write(&short, [5u8; 16]).unwrap();
        std::fs::set_permissions(&short, std::fs::Permissions::from_mode(0o600)).unwrap();
        assert!(obtain(&KeyFileItem::new(short), &mut counter()).unwrap_err().contains("not usable"));
        let _ = std::fs::remove_dir_all(dir);
    }

    /// An item whose create says "made" but keeps another value (a second start's write landed after ours, as CredWriteW or
    /// CreateItem(replace=false) allow): the key used is the one stored, read back, never the one we made (F3).
    struct LyingCreate {
        stored: RefCell<Option<Vec<u8>>>,
        other: Vec<u8>,
    }

    impl KeyItem for LyingCreate {
        fn read(&self) -> Result<Option<Secret>, String> {
            Ok(self.stored.borrow().clone().map(Secret::new))
        }
        fn create(&self, _data: &[u8]) -> Result<bool, String> {
            *self.stored.borrow_mut() = Some(self.other.clone());
            Ok(true)
        }
    }

    #[test]
    fn after_a_create_the_stored_key_is_read_back_and_used() {
        let item = LyingCreate { stored: RefCell::new(None), other: vec![9u8; KEY_LEN] };
        let k = obtain(&item, &mut counter()).unwrap();
        assert_eq!(k.0.to_vec(), vec![9u8; KEY_LEN]);
    }

    #[test]
    fn more_than_one_keyring_item_is_refused() {
        assert!(one_item_at_most(0).is_ok() && one_item_at_most(1).is_ok());
        let e = one_item_at_most(2).unwrap_err();
        assert!(e.contains("2 items") && e.contains("Nothing was changed"), "{e}");
    }

    fn place(tag: &str) -> (PathBuf, Place, PathBuf) {
        let root = tmp_dir(tag);
        let data = root.join("data");
        let records = root.join("state").join(SIDECAR_APP_ID).join(RECORDS_SUBDIR);
        (root.clone(), Place::new(&data, Some(records.clone())), records)
    }

    fn save_record(records: &Path) {
        let d = records.join("app").join("model");
        std::fs::create_dir_all(&d).unwrap();
        std::fs::write(d.join("me_0123456789.enc"), b"ciphertext").unwrap();
    }

    /// An absent Secret Service (connect answers None).
    struct NoService;
    impl KeyItem for NoService {
        fn read(&self) -> Result<Option<Secret>, String> {
            unreachable!()
        }
        fn create(&self, _: &[u8]) -> Result<bool, String> {
            unreachable!()
        }
    }

    #[test]
    fn a_keyring_that_does_not_answer_after_it_was_used_never_leads_to_a_key_file() {
        // F1: the keyring held the key (marker), today it is absent (KeePassXC not started, no session bus): fail closed
        let (root, place, records) = place("ss-absent");
        let file = KeyFileItem::new(root.join("data").join(KEY_FILE));
        let keyring = Fake::default();
        let (k1, kind) = linux_choose(&place, &file, || Ok(Some(keyring)), &mut counter()).unwrap();
        assert_eq!(kind, StoreKind::SecretService);
        assert_eq!(place.marked().unwrap().as_deref(), Some("secret-service"));
        save_record(&records);
        let e = linux_choose::<NoService>(&place, &file, || Ok(None), &mut counter()).unwrap_err();
        assert!(e.contains("keyring") && e.contains("KeePassXC") && e.contains("Nothing was changed"), "{e}");
        assert!(e.contains(&place.marker.display().to_string()), "the words name the note to remove for a fresh start");
        assert!(!file.exists(), "no key file was made");
        // the keyring answers again: the same key
        let again = Fake { data: RefCell::new(Some(k1.0.to_vec())), ..Default::default() };
        let (k2, _) = linux_choose(&place, &file, || Ok(Some(again)), &mut |_b: &mut [u8]| panic!("no new key")).unwrap();
        assert_eq!(k1.0, k2.0);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn without_a_marker_no_key_is_made_while_saved_credentials_exist() {
        // F1: the marker is missing (an older launcher, or removed) and the item is missing, but records exist
        let (root, place, records) = place("records");
        save_record(&records);
        let item = Fake::default();
        let e = place.establish(StoreKind::MacosKeychain, &item, &mut counter()).unwrap_err();
        assert!(e.contains("Saved keys exist") && e.contains("Nothing was changed"), "{e}");
        assert_eq!(*item.creates.borrow(), 0);
        assert!(place.marked().unwrap().is_none(), "nothing is noted for a key that was not established");
        // a symlinked record does not count; a real one does
        let _ = std::fs::remove_dir_all(&records);
        std::fs::create_dir_all(records.join("app")).unwrap();
        #[cfg(unix)]
        std::os::unix::fs::symlink(root.join("elsewhere.enc"), records.join("app").join("x.enc")).unwrap();
        assert!(!records_exist(&records));
        let k = place.establish(StoreKind::MacosKeychain, &item, &mut counter()).unwrap();
        assert_eq!(item.data.borrow().as_deref(), Some(&k.0[..]));
        assert_eq!(place.marked().unwrap().as_deref(), Some("macos-keychain"));
        // an unknown records folder counts as "there may be some"
        let unknown = Place::new(&root.join("data2"), None);
        assert!(unknown.establish(StoreKind::MacosKeychain, &Fake::default(), &mut counter()).is_err());
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn a_key_check_of_a_lost_key_counts_as_a_record_and_the_words_give_the_way_out() {
        // review N1: the sidecar wrote key-check with key A and nothing was saved; key A is gone from the OS store. A new key B
        // would be refused by the sidecar forever, so none is made, and the words say what to move away and that nothing is lost.
        let (root, place, records) = place("keycheck");
        std::fs::create_dir_all(&records).unwrap();
        std::fs::write(records.join(KEY_CHECK_FILE), b"v1:0123abcd").unwrap();
        assert_eq!(records_state(&records), Records::CheckOnly);
        assert!(records_exist(&records));
        let item = Fake::default();
        let e = place.establish(StoreKind::MacosKeychain, &item, &mut counter()).unwrap_err();
        assert_eq!(*item.creates.borrow(), 0, "no key is made");
        let folder = records.display().to_string();
        assert!(e.contains(&folder) && e.contains("nothing is lost") && e.contains("move the folder"), "{e}");
        assert!(e.contains("delete the file key-check") && !e.contains("Saved keys exist"), "{e}");
        assert!(place.marked().unwrap().is_none());
        // the reset the words give: the folder moved away, the next start makes a key
        std::fs::rename(&records, root.join("set-aside")).unwrap();
        assert_eq!(records_state(&records), Records::None);
        let k = place.establish(StoreKind::MacosKeychain, &item, &mut counter()).unwrap();
        assert_eq!(item.data.borrow().as_deref(), Some(&k.0[..]));
        // an empty key-check is a torn write that names no key; a link under that name is set aside like a check value
        let _ = std::fs::remove_dir_all(root.join("set-aside"));
        std::fs::create_dir_all(&records).unwrap();
        std::fs::write(records.join(KEY_CHECK_FILE), b"").unwrap();
        assert_eq!(records_state(&records), Records::None);
        std::fs::remove_file(records.join(KEY_CHECK_FILE)).unwrap();
        #[cfg(unix)]
        {
            std::os::unix::fs::symlink(root.join("elsewhere"), records.join(KEY_CHECK_FILE)).unwrap();
            assert_eq!(records_state(&records), Records::CheckOnly);
            std::fs::remove_file(records.join(KEY_CHECK_FILE)).unwrap();
        }
        std::fs::create_dir_all(records.join(KEY_CHECK_FILE)).unwrap();
        assert_eq!(records_state(&records), Records::Saved, "an odd entry under that name is not guessed at");
        let _ = std::fs::remove_dir_all(root);
    }

    /// B8-01 W-N2: the home learns that the key read now does not open the saved keys, in the sidecar's words, from the key check
    /// value beside them (the same value as agentic_os/desktop_credentials.py `_check_value`); nothing is claimed otherwise.
    #[test]
    fn a_key_that_does_not_open_the_saved_keys_is_said_in_the_sidecars_words() {
        let (root, _place, records) = place("mismatch");
        let key = MasterKey::from_slice(&(1u8..=32).collect::<Vec<u8>>()).unwrap();
        // the sidecar's own value for this key (computed by its _check_value): the launcher agrees, byte for byte
        let own = b"v1:bad1b3d86446fc5b3cc2bd677532df9bc67d43beb73deaacdd8370cfad3a7bd4";
        assert_eq!(key_check_value(&key), own.to_vec());
        assert_eq!(key_mismatch(&records, &key), None, "no folder: nothing claimed");
        std::fs::create_dir_all(&records).unwrap();
        assert_eq!(key_mismatch(&records, &key), None, "no check value yet: nothing claimed");
        std::fs::write(records.join(KEY_CHECK_FILE), [&own[..], b"\n"].concat()).unwrap();
        assert_eq!(key_mismatch(&records, &key), None, "this key's value (with the newline the sidecar writes)");
        std::fs::write(records.join(KEY_CHECK_FILE), b"").unwrap();
        assert_eq!(key_mismatch(&records, &key), None, "an empty value names no key");
        // another key's value, nothing saved: the sidecar's KEY_LOST_NOTHING_SAVED
        std::fs::write(records.join(KEY_CHECK_FILE), b"v1:0123abcd\n").unwrap();
        let w = key_mismatch(&records, &key).unwrap();
        assert!(w.starts_with(&format!("The key {STORE_NAME} gave the app is not the one its credential store was set up with")), "{w}");
        assert!(w.contains("no saved key is left in that store") && w.contains(&records.display().to_string()), "{w}");
        // another key's value, keys saved: the sidecar's key_mismatch_words
        save_record(&records);
        assert_eq!(
            key_mismatch(&records, &key).unwrap(),
            format!(
                "The keys saved in this app were locked with a different key than the one {STORE_NAME} gave the app now, so they cannot be \
                 opened. Nothing was changed. If {STORE_ITEM} was replaced or removed, restore it and start the app again."
            )
        );
        let w = key_mismatch(&records, &key).unwrap();
        assert!(!w.contains("bad1b3") && !w.contains("0123abcd"), "never a check value");
        let _ = std::fs::remove_dir_all(root);
    }

    /// B8-01 N-D4: the causes that unlocking does not fix are known to the home by the words the launcher gives for them.
    #[test]
    fn the_causes_unlocking_does_not_fix_are_recognised() {
        let dir = Path::new("/x/credentials");
        let marker = Path::new("/x/where");
        assert!(unlock_does_not_help(&records_words(dir, Records::Saved)));
        assert!(unlock_does_not_help(&records_words(dir, Records::CheckOnly)));
        assert!(unlock_does_not_help(&marker_words("key-file", StoreKind::SecretService, marker)));
        assert!(unlock_does_not_help(&marker_words("macos-keychain", StoreKind::KeyFile, marker)));
        assert!(!unlock_does_not_help(&marker_words("secret-service", StoreKind::KeyFile, marker)), "a keyring that did not answer");
        assert!(!unlock_does_not_help(KEY_TIMEOUT));
        assert!(!unlock_does_not_help("Your keyring stayed locked (the prompt was dismissed), so saved keys cannot be opened."));
        assert!(!unlock_does_not_help(""));
    }

    #[test]
    fn the_words_for_saved_keys_say_what_is_lost_and_how_to_start_again() {
        let (root, place, records) = place("savedwords");
        save_record(&records);
        std::fs::write(records.join(KEY_CHECK_FILE), b"v1:0123abcd").unwrap();
        assert_eq!(records_state(&records), Records::Saved, "a saved record wins over the check value");
        let e = place.establish(StoreKind::MacosKeychain, &Fake::default(), &mut counter()).unwrap_err();
        let folder = records.display().to_string();
        assert!(e.contains("Saved keys exist") && e.contains(&folder) && e.contains("restore it"), "{e}");
        assert!(e.contains("must be entered again") && e.contains("move the folder") && e.contains("put back"), "{e}");
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn a_marker_of_another_store_stops_the_start_and_a_gone_key_file_is_not_replaced_by_the_keyring() {
        let (root, place, _records) = place("marker");
        std::fs::create_dir_all(root.join("data")).unwrap();
        std::fs::write(&place.marker, "key-file\n").unwrap();
        let file = KeyFileItem::new(root.join("data").join(KEY_FILE));
        let keyring = Fake::default();
        let e = linux_choose(&place, &file, || Ok(Some(keyring)), &mut counter()).unwrap_err();
        assert!(e.contains("key file") && e.contains("missing"), "{e}");
        std::fs::write(&place.marker, "nonsense").unwrap();
        assert!(place.establish(StoreKind::MacosKeychain, &Fake::default(), &mut counter()).unwrap_err().contains("not readable"));
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn the_records_folder_is_found_where_the_sidecar_keeps_it() {
        let env = |pairs: &'static [(&'static str, &'static str)]| move |k: &str| pairs.iter().find(|(n, _)| *n == k).map(|(_, v)| v.to_string());
        assert_eq!(
            records_dir_for("macos", &env(&[("HOME", "/Users/u")])).unwrap(),
            PathBuf::from("/Users/u/Library/Application Support/io.redevops.agentic-apps/credentials")
        );
        assert_eq!(
            records_dir_for("linux", &env(&[("HOME", "/home/u"), ("XDG_STATE_HOME", "/home/u/.st")])).unwrap(),
            PathBuf::from("/home/u/.st/io.redevops.agentic-apps/credentials")
        );
        assert_eq!(
            records_dir_for("linux", &env(&[("HOME", "/home/u"), ("XDG_STATE_HOME", "relative")])).unwrap(),
            PathBuf::from("/home/u/.local/state/io.redevops.agentic-apps/credentials")
        );
        assert_eq!(
            records_dir_for("windows", &env(&[("LOCALAPPDATA", "C:/Users/u/AppData/Local")])).unwrap(),
            PathBuf::from("C:/Users/u/AppData/Local").join("io.redevops.agentic-apps").join("credentials")
        );
        assert!(records_dir_for("linux", &env(&[])).is_none());
    }

    #[test]
    fn two_starts_take_the_key_lock_one_after_the_other() {
        let (root, place, _records) = place("lock");
        let held = place.lock().unwrap();
        let other = std::fs::OpenOptions::new().read(true).write(true).open(&place.lock).unwrap();
        assert!(matches!(other.try_lock(), Err(std::fs::TryLockError::WouldBlock)), "a second start waits");
        drop(held);
        // another test's child process can hold a copy of the descriptor for the moment between its fork and exec (the lock
        // belongs to the open file, not the process), so the lock is free again within a short while, not at once
        // (taken once: on Windows a second lock through the same handle is refused even when this handle holds it)
        let end = std::time::Instant::now() + std::time::Duration::from_secs(5);
        let mut taken = other.try_lock().is_ok();
        while !taken && std::time::Instant::now() < end {
            std::thread::sleep(std::time::Duration::from_millis(20));
            taken = other.try_lock().is_ok();
        }
        assert!(taken);
        let _ = std::fs::remove_dir_all(root);
    }

    #[cfg(unix)]
    #[test]
    fn an_empty_key_file_is_made_again_only_while_no_credentials_exist() {
        use std::os::unix::fs::PermissionsExt;
        let dir = tmp_dir("empty");
        let path = dir.join(KEY_FILE);
        std::fs::write(&path, b"").unwrap();
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600)).unwrap();
        let item = KeyFileItem::new(path.clone());
        let e = item.recover_empty(Records::Saved).unwrap_err();
        assert!(e.contains("empty") && e.contains("Nothing was changed") && e.contains("must then be"), "{e}");
        let e = item.recover_empty(Records::CheckOnly).unwrap_err();
        assert!(e.contains("nothing is lost") && e.contains("Nothing was changed"), "{e}");
        assert!(path.exists());
        item.recover_empty(Records::None).unwrap();
        assert!(!path.exists());
        let k = obtain(&item, &mut counter()).unwrap();
        assert_eq!(std::fs::read(&path).unwrap(), k.0.to_vec());
        item.recover_empty(Records::None).unwrap();
        assert!(path.exists(), "a complete key file is never removed");
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn copies_that_carry_the_key_are_zeroed() {
        let mut v = vec![7u8; 4];
        zero_bytes(&mut v);
        assert_eq!(v, vec![0u8; 4]);
        let mut s = String::from("abc");
        zero_string(&mut s);
        assert_eq!(s.as_bytes(), &[0u8; 3]);
        let mut m = serde_json::Map::new();
        m.insert(RECORD_KEY.to_string(), serde_json::Value::String("k".repeat(43)));
        take_and_zero(&mut m, RECORD_KEY);
        assert!(m.is_empty());
        assert_eq!(format!("{:?}", Secret::new(vec![1; 32])), "Secret(32 bytes)");
        assert_eq!(format!("{:?}", MasterKey([1; KEY_LEN]).encoded()), "SecretString(..)");
    }

    #[test]
    fn a_second_copy_of_the_app_finds_the_first_one() {
        let dir = tmp_dir("instance");
        let first = instance_lock(&dir);
        assert!(matches!(first, Instance::Only(_)));
        assert!(matches!(instance_lock(&dir), Instance::Another));
        drop(first);
        // as in two_starts_take_the_key_lock_one_after_the_other: another test's child process can hold a copy of the lock's
        // descriptor between its fork and exec, so the lock is free again within a short while, not at once
        let end = std::time::Instant::now() + std::time::Duration::from_secs(5);
        let mut again = instance_lock(&dir);
        while matches!(again, Instance::Another) && std::time::Instant::now() < end {
            std::thread::sleep(std::time::Duration::from_millis(20));
            again = instance_lock(&dir);
        }
        assert!(matches!(again, Instance::Only(_)));
        drop(again);
        // review N7: the second copy leaves a show request, the first one takes it once
        assert!(!take_show_request(&dir));
        assert!(request_show(&dir));
        assert!(request_show(&dir), "a second request while one waits is fine");
        assert!(take_show_request(&dir));
        assert!(!take_show_request(&dir), "one request shows the window once");
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn keychain_read_order_finds_the_items_of_both_builds_and_keeps_the_store_build_to_its_own_keychain() {
        use std::cell::Cell;
        let asked = Cell::new(0);
        let login = |r: Result<Option<u8>, i32>| {
            let asked = &asked;
            move || {
                asked.set(asked.get() + 1);
                r
            }
        };
        for mas in [false, true] {
            asked.set(0);
            assert_eq!(keychain_read_order(Ok(Some(1u8)), login(Ok(Some(2))), mas), Ok(Some(1)), "found: used");
            assert_eq!(asked.get(), 0, "a found item never leads to the login keychain");
            assert_eq!(keychain_read_order(Err(SEC_MISSING_ENTITLEMENT), login(Ok(Some(2))), mas), Ok(Some(2)));
            assert_eq!(asked.get(), 1, "errSecMissingEntitlement: the login keychain, in both flavours");
            assert_eq!(keychain_read_order(Err(-25308), login(Ok(Some(2))), mas), Err(-25308), "a locked keychain is reported");
            assert_eq!(asked.get(), 1, "any other status is returned, not swallowed");
        }
        asked.set(0);
        assert_eq!(keychain_read_order(Ok(None), login(Ok(Some(2))), false), Ok(Some(2)), "macOS 27: not found, then the login keychain");
        assert_eq!(keychain_read_order(Ok(None), login(Ok(None)), false), Ok(None), "no item anywhere: a new key may be made");
        assert_eq!(keychain_read_order(Ok(None), login(Err(-25293)), false), Err(-25293), "the login keychain's refusal is reported");
        assert_eq!(asked.get(), 3);
        asked.set(0);
        assert_eq!(keychain_read_order(Ok(None), login(Ok(Some(2))), true), Ok(None), "the Store build stays in its own keychain");
        assert_eq!(asked.get(), 0, "the Store build never asks the login keychain");
    }

    /// The real Keychain, with a SCRATCH item only (never one of the app's): run by hand with
    /// `RDO_CREDENTIALS_ITEM_SERVICE=io.redevops.isuite-b-scratch.<random> cargo test keychain_scratch -- --ignored`.
    #[cfg(target_os = "macos")]
    #[test]
    #[ignore]
    fn keychain_scratch_item_round_trip() {
        let name = std::env::var(OVERRIDE_ENV).expect("set a scratch item name");
        assert_eq!(service(), name.trim(), "only a scratch name is used");
        let item = KeychainItem::new(service());
        let k1 = obtain(&item, &mut os_random).unwrap();
        let k2 = obtain(&item, &mut |_b: &mut [u8]| panic!("read back, not created again")).unwrap();
        assert_eq!(k1.0, k2.0);
        assert_eq!(keychain::delete_scratch(&service()), 0);
        assert!(item.read().unwrap().is_none());
    }
}
