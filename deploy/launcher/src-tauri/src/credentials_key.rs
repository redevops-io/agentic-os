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

/// Where the master key is kept. The real ones are the OS items below; the tests use fakes.
pub trait KeyItem {
    /// The item's data, or None when there is no item.
    fn read(&self) -> Result<Option<Vec<u8>>, String>;
    /// Create the item with `data`. Ok(false): an item already exists (another start created it first).
    fn create(&self, data: &[u8]) -> Result<bool, String>;
}

/// The master key, held in memory only. Zeroed when dropped; never printed.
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
    pub fn encoded(&self) -> String {
        crate::capability::b64url_encode(&self.0)
    }

    /// The sidecar's record line, newline-terminated: the key and where it is kept.
    pub fn record_line(&self, kind: StoreKind) -> String {
        format!("{}\n", serde_json::json!({ RECORD_KEY: self.encoded(), STORE_KEY: kind.as_str() }))
    }
}

impl Clone for MasterKey {
    fn clone(&self) -> Self {
        Self(self.0)
    }
}

impl Drop for MasterKey {
    fn drop(&mut self) {
        for b in self.0.iter_mut() {
            // SAFETY: a plain write to memory this value owns; volatile so that the compiler keeps it.
            unsafe { std::ptr::write_volatile(b, 0) };
        }
    }
}

impl std::fmt::Debug for MasterKey {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("MasterKey(..)")
    }
}

const UNUSABLE: &str = "The app's credential key is not usable, so saved keys cannot be opened. Nothing was changed.";

/// The master key from `item`, created on the first start: read; when there is no item, make 32 random bytes and create
/// it; when another start created it in the meantime, read that one. An item of the wrong size is never overwritten (that
/// would make every saved credential unreadable for good): it is an error.
pub fn obtain(item: &dyn KeyItem, random: &mut dyn FnMut(&mut [u8]) -> Result<(), String>) -> Result<MasterKey, String> {
    if let Some(data) = item.read()? {
        return MasterKey::from_slice(&data).ok_or_else(|| UNUSABLE.to_string());
    }
    let mut fresh = MasterKey([0u8; KEY_LEN]);
    random(&mut fresh.0)?;
    if fresh.0.iter().all(|b| *b == 0) {
        return Err("The system gave no random bytes for the credential key.".to_string());
    }
    if item.create(&fresh.0)? {
        return Ok(fresh);
    }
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
}

/// The key of this computer's store for this build. `data_dir` is the app's per-user data directory (the key file's place,
/// used on Linux without a Secret Service only).
#[cfg(target_os = "macos")]
pub fn obtain_for_platform(_data_dir: &Path) -> Result<(MasterKey, StoreKind), String> {
    obtain(&KeychainItem::new(service()), &mut os_random).map(|k| (k, StoreKind::MacosKeychain))
}

#[cfg(windows)]
pub fn obtain_for_platform(_data_dir: &Path) -> Result<(MasterKey, StoreKind), String> {
    obtain(&CredentialManagerItem::new(&service()), &mut os_random).map(|k| (k, StoreKind::WindowsCredentialManager))
}

#[cfg(target_os = "linux")]
pub fn obtain_for_platform(data_dir: &Path) -> Result<(MasterKey, StoreKind), String> {
    let file = KeyFileItem::new(data_dir.join(KEY_FILE));
    if file.exists() {
        // keys saved under the file's key stay readable: the file wins once it exists
        return obtain(&file, &mut os_random).map(|k| (k, StoreKind::KeyFile));
    }
    match secret_service::SecretServiceItem::connect(&service())? {
        Some(item) => obtain(&item, &mut os_random).map(|k| (k, StoreKind::SecretService)),
        None => obtain(&file, &mut os_random).map(|k| (k, StoreKind::KeyFile)),
    }
}

#[cfg(not(any(target_os = "macos", windows, target_os = "linux")))]
pub fn obtain_for_platform(data_dir: &Path) -> Result<(MasterKey, StoreKind), String> {
    obtain(&KeyFileItem::new(data_dir.join(KEY_FILE)), &mut os_random).map(|k| (k, StoreKind::KeyFile))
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
}

impl KeyItem for KeyFileItem {
    fn read(&self) -> Result<Option<Vec<u8>>, String> {
        let md = match std::fs::symlink_metadata(&self.path) {
            Ok(md) => md,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
            Err(e) => return Err(format!("The credential key file could not be read ({}).", e.kind())),
        };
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
        let mut buf = Vec::with_capacity(KEY_LEN);
        std::fs::File::open(&self.path)
            .and_then(|f| f.take(KEY_LEN as u64 + 1).read_to_end(&mut buf))
            .map_err(|e| format!("The credential key file could not be read ({}).", e.kind()))?;
        Ok(Some(buf))
    }

    fn create(&self, data: &[u8]) -> Result<bool, String> {
        let dir = self.path.parent().ok_or_else(|| "The credential key file has no folder.".to_string())?;
        crate::opener::ensure_private_dir(dir).map_err(|e| format!("The credential key's folder could not be made private ({}).", e.kind()))?;
        let mut opts = std::fs::OpenOptions::new();
        opts.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            opts.mode(0o600);
        }
        let mut f = match opts.open(&self.path) {
            Ok(f) => f,
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => return Ok(false),
            Err(e) => return Err(format!("The credential key file could not be created ({}).", e.kind())),
        };
        use std::io::Write;
        let written = f.write_all(data).and_then(|_| f.sync_all());
        if let Err(e) = written {
            drop(f);
            let _ = std::fs::remove_file(&self.path);
            return Err(format!("The credential key file could not be written ({}).", e.kind()));
        }
        Ok(true)
    }
}

// ── macOS: the Keychain item (both flavours) ─────────────────────────────────────────────────────────────────

#[cfg(target_os = "macos")]
pub use keychain::KeychainItem;

#[cfg(target_os = "macos")]
mod keychain {
    use super::{KeyItem, ACCOUNT, LABEL};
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
    const ERR_MISSING_ENTITLEMENT: i32 = -34018;

    fn words(status: i32) -> String {
        match status {
            ERR_INTERACTION_NOT_ALLOWED => "the Keychain is locked".to_string(),
            ERR_MISSING_ENTITLEMENT => "this copy of the app may not use the Keychain".to_string(),
            s => format!("Keychain error {s}"),
        }
    }

    /// The app's own generic-password item. The data protection keychain (the one Apple recommends; the Store build's
    /// application identifier gives it its own access group) is used first. A build without that entitlement (the
    /// Developer ID build, an ad hoc test build) gets errSecMissingEntitlement there and uses the login keychain instead,
    /// where the item belongs to this app's code signature.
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

    fn copy(service: &str, data_protection: bool) -> Result<Option<Vec<u8>>, i32> {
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
                Ok(Some(data.bytes().to_vec()))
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
        fn read(&self) -> Result<Option<Vec<u8>>, String> {
            match copy(&self.service, true) {
                Ok(v) => Ok(v),
                Err(ERR_MISSING_ENTITLEMENT) => copy(&self.service, false).map_err(words),
                Err(s) => Err(words(s)),
            }
            .map_err(|w| format!("The credential key could not be read ({w})."))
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
    use super::{KeyItem, ACCOUNT, LABEL};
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
        fn read(&self) -> Result<Option<Vec<u8>>, String> {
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
                    Vec::new()
                } else {
                    std::slice::from_raw_parts(c.CredentialBlob, c.CredentialBlobSize as usize).to_vec()
                };
                CredFree(cred as *const core::ffi::c_void);
                bytes
            };
            Ok(Some(data))
        }

        fn create(&self, data: &[u8]) -> Result<bool, String> {
            // CredWriteW replaces an existing credential: look first, so that a key another start wrote is never replaced.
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
            for b in blob.iter_mut() {
                // SAFETY: a plain write to memory this function owns.
                unsafe { std::ptr::write_volatile(b, 0) };
            }
            if ok == 0 {
                // SAFETY: reads the calling thread's last error.
                let err = unsafe { GetLastError() };
                return Err(format!("The credential key could not be saved (Credential Manager error {err})."));
            }
            Ok(true)
        }
    }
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
    use super::{KeyItem, LABEL};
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

    type Secret = (DPath<'static>, Vec<u8>, Vec<u8>, String);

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
        fn read(&self) -> Result<Option<Vec<u8>>, String> {
            let (unlocked, locked) = self.search()?;
            let item = match (unlocked.into_iter().next(), locked.into_iter().next()) {
                (Some(i), _) => i,
                (None, Some(i)) => {
                    self.unlock(vec![i.clone()])?;
                    i
                }
                (None, None) => return Ok(None),
            };
            let (secret,): (Secret,) = self
                .conn
                .with_proxy(DEST, item, CALL)
                .method_call(IFACE_ITEM, "GetSecret", (self.session.clone(),))
                .map_err(|e| words("read", &e))?;
            Ok(Some(secret.2))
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
            let secret: Secret = (self.session.clone(), Vec::new(), data.to_vec(), "application/octet-stream".to_string());
            let (item, prompt): (DPath<'static>, DPath<'static>) = self
                .conn
                .with_proxy(DEST, collection, CALL)
                .method_call(IFACE_COLLECTION, "CreateItem", (props, secret, false))
                .map_err(|e| words("saved", &e))?;
            if item == root() {
                self.prompt(prompt)?;
            }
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
        fn read(&self) -> Result<Option<Vec<u8>>, String> {
            *self.reads.borrow_mut() += 1;
            if self.fail_read {
                return Err("The credential key could not be read (the Keychain is locked).".to_string());
            }
            Ok(self.data.borrow().clone())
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
            let line = k.record_line(kind);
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
        assert_eq!(*item.reads.borrow(), 1);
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
        assert_eq!(item.read().unwrap(), None);
        let k1 = obtain(&item, &mut counter()).unwrap();
        assert!(item.exists());
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(std::fs::metadata(dir.join(KEY_FILE)).unwrap().permissions().mode() & 0o777, 0o600);
            assert_eq!(std::fs::metadata(&dir).unwrap().permissions().mode() & 0o777, 0o700);
        }
        let k2 = obtain(&item, &mut |_b: &mut [u8]| panic!("no new key once one exists")).unwrap();
        assert_eq!(k1.0, k2.0);
        assert!(!item.create(&[3u8; KEY_LEN]).unwrap(), "an existing file is never replaced");
        assert_eq!(item.read().unwrap().unwrap(), k1.0.to_vec());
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
        assert_eq!(item.read().unwrap(), None);
    }
}
