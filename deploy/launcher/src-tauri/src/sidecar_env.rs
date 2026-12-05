// The environment the sidecar starts with: named variables, not a copy of the launcher's.
//
// A launcher started from Finder, the Dock, the Start menu or a desktop session inherits whatever that session exported:
// cloud keys, registry tokens, other programs' secrets. The sidecar is started with `env_clear()` and only:
//
//   1. the base names a process needs (path, home and temporary directories, locale, time zone, XDG directories, the
//      user name, and on Windows the system variables), plus the session-bus address and runtime directory on Linux,
//      which the OS keyring (Secret Service) needs: the sidecar keeps references in that keyring;
//   2. the platform's own settings: names under AGENTIC_OS_, PROJECTS_, REDEVOPS_, RDO_, MISSION_, PERMISSIONS_,
//      AGENT_GATEWAY_, SIDEKICK_ and OUTCOMES_ that do not read as a credential (`looks_like_credential`), and the few
//      named in PLATFORM_SETTINGS that only look like one (a file path, a variable name, a flag);
//   3. network settings: proxies and certificate authorities;
//   4. PROVIDER_KEYS, an explicit list of credentials the runtime still reads from its environment (model-provider keys
//      and the keys that open its secret store), until each is read through a key reference; plus the one variable that
//      REDEVOPS_KEEPASSXC_PASSWORD_ENV names, which holds the KeePassXC master password;
//   5. the names the user lists in AGENTIC_OS_SIDECAR_ENV (comma- or space-separated). A credential may be listed there
//      on purpose (an integration key the user exports in the session); a name that makes a process load other code
//      (LD_*, DYLD_*, PYTHON*, NODE_OPTIONS, ...) never passes.
//
// An allowlist is not isolation: the sidecar runs as the same user and can read that user's files. It closes one route,
// inheritance, by which a session's secrets reached the runtime and every child it starts.

use std::collections::HashSet;
use std::ffi::{OsStr, OsString};
use std::process::Command;

pub const SETTING: &str = "AGENTIC_OS_SIDECAR_ENV";

const BASE_NAMES: &[&str] = &[
    "PATH", "HOME", "TMPDIR", "TMP", "TEMP", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "LC_NUMERIC",
    "LC_TIME", "LC_COLLATE", "LC_MONETARY", "TZ", "USER", "LOGNAME", "USERNAME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
    "XDG_CACHE_HOME", "XDG_STATE_HOME",
];

#[cfg(windows)]
const PLATFORM_NAMES: &[&str] = &[
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
    "COMPUTERNAME", "USERDOMAIN",
];
#[cfg(target_os = "linux")]
const PLATFORM_NAMES: &[&str] = &["DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR"];
#[cfg(not(any(windows, target_os = "linux")))]
const PLATFORM_NAMES: &[&str] = &[];

const NETWORK_NAMES: &[&str] = &[
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
];

const PLATFORM_PREFIXES: &[&str] = &[
    "AGENTIC_OS_", "PROJECTS_", "REDEVOPS_", "RDO_", "MISSION_", "PERMISSIONS_", "AGENT_GATEWAY_", "SIDEKICK_", "OUTCOMES_",
];

/// Credentials the runtime reads from its environment today, passed by name until each is read through a key
/// reference (docs/SECRETS.md, "What the desktop runtime inherits").
pub const PROVIDER_KEYS: &[&str] = &[
    "OPENAI_API_KEY", "RDO_LLM_API_KEY", "MISSION_PLANNER_API_KEY", "SIDEKICK_MODEL_API_KEY",
    "REDEVOPS_SECRET_MASTER_KEY", "VAULT_ADDR", "VAULT_TOKEN",
];

/// Platform settings whose names read like credentials but hold a path, a variable name or a flag, never a secret.
const PLATFORM_SETTINGS: &[&str] = &[
    "REDEVOPS_SECRETS_FILE", "REDEVOPS_SECRETS_AUTO", "REDEVOPS_SECRETS_NO_KEYRING", "REDEVOPS_SECRETS_AUTHORITY_FILE",
    "REDEVOPS_SECRET_BACKEND", "REDEVOPS_SECRET_DIR", "REDEVOPS_KEEPASSXC_KEYFILE", "REDEVOPS_KEEPASSXC_PASSWORD_ENV",
    "PERMISSIONS_KEY_FILE", "PERMISSIONS_REQUIRE_KEY",
];

const KEEPASSXC_PASSWORD_ENV: &str = "REDEVOPS_KEEPASSXC_PASSWORD_ENV";

/// A name that reads as a credential (by name only; values are never looked at).
pub fn looks_like_credential(name: &str) -> bool {
    let n = name.to_ascii_uppercase();
    const PARTS: &[&str] = &[
        "TOKEN", "SECRET", "PASSW", "PASSPHRASE", "API_KEY", "APIKEY", "ACCESS_KEY", "PRIVATE_KEY", "SIGNING_KEY",
        "MASTER_KEY", "CREDENTIAL", "COOKIE", "AUTHORIZATION", "DSN", "BASIC_AUTH",
    ];
    const ENDS: &[&str] = &["_KEY", "_PASS", "_PWD", "_PW", "_AUTH", "_KEY_FILE", "_KEYFILE"];
    PARTS.iter().any(|p| n.contains(p)) || ENDS.iter().any(|e| n.ends_with(e))
}

/// A name that makes a process load or run code it was not asked to: never passed, whatever the setting says.
pub fn injects_code(name: &str) -> bool {
    let n = name.to_ascii_uppercase();
    const PREFIXES: &[&str] = &["LD_", "DYLD_", "PYTHON", "BASH_FUNC_", "GIT_CONFIG"];
    const NAMES: &[&str] = &[
        "NODE_OPTIONS", "NODE_PATH", "BASH_ENV", "ENV", "ZDOTDIR", "PROMPT_COMMAND", "SHELLOPTS", "BASHOPTS", "PERL5OPT",
        "PERL5LIB", "PERLLIB", "RUBYOPT", "RUBYLIB", "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "JDK_JAVA_OPTIONS", "CLASSPATH",
        "GIT_SSH", "GIT_SSH_COMMAND", "GIT_EXEC_PATH", "GIT_PROXY_COMMAND", "EDITOR", "VISUAL", "PAGER", "LESSOPEN",
        "LESSCLOSE", "IFS",
    ];
    PREFIXES.iter().any(|p| n.starts_with(p)) || NAMES.contains(&n.as_str())
}

fn split_names(value: &OsStr) -> Vec<String> {
    value
        .to_string_lossy()
        .split(|c: char| c == ',' || c.is_whitespace())
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string())
        .collect()
}

/// The sidecar's environment, from the parent's variables. Pure: the tests give it a planted parent.
pub fn sidecar_environment<I>(parent: I) -> Vec<(OsString, OsString)>
where
    I: IntoIterator<Item = (OsString, OsString)>,
{
    let parent: Vec<(OsString, OsString)> = parent.into_iter().collect();
    let lookup = |name: &str| -> Option<&OsString> {
        parent.iter().find(|(k, _)| k.to_string_lossy().eq_ignore_ascii_case(name)).map(|(_, v)| v)
    };
    let mut named: HashSet<String> = HashSet::new();
    for n in BASE_NAMES.iter().chain(PLATFORM_NAMES).chain(NETWORK_NAMES).chain(PROVIDER_KEYS).chain(PLATFORM_SETTINGS) {
        named.insert(n.to_ascii_uppercase());
    }
    if let Some(v) = lookup(KEEPASSXC_PASSWORD_ENV) {
        let n = v.to_string_lossy().trim().to_string();
        if !n.is_empty() && !injects_code(&n) {
            named.insert(n.to_ascii_uppercase());
        }
    }
    if let Some(v) = lookup(SETTING) {
        for n in split_names(v) {
            if !injects_code(&n) {
                named.insert(n.to_ascii_uppercase());
            }
        }
    }
    let mut out: Vec<(OsString, OsString)> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    for (k, v) in &parent {
        let name = k.to_string_lossy().to_string();
        let upper = name.to_ascii_uppercase();
        if name.is_empty() || name.contains('=') || seen.contains(&upper) || injects_code(&name) {
            continue;
        }
        let by_prefix = PLATFORM_PREFIXES.iter().any(|p| upper.starts_with(p)) && !looks_like_credential(&name);
        if named.contains(&upper) || by_prefix {
            seen.insert(upper);
            out.push((k.clone(), v.clone()));
        }
    }
    out
}

/// A command for the sidecar binary that starts from the allowlisted environment of `parent`.
pub fn command_with_parent<I>(program: impl AsRef<OsStr>, parent: I) -> Command
where
    I: IntoIterator<Item = (OsString, OsString)>,
{
    let mut cmd = Command::new(program);
    cmd.env_clear().envs(sidecar_environment(parent));
    cmd
}

/// A command for the sidecar binary that starts from the allowlisted environment of this launcher.
pub fn command(program: impl AsRef<OsStr>) -> Command {
    command_with_parent(program, std::env::vars_os())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    const CANARIES: &[&str] = &[
        "AWS_SECRET_ACCESS_KEY", "AWS_ACCESS_KEY_ID", "GITHUB_TOKEN", "GHCR_TOKEN", "STRIPE_SECRET_KEY", "ANTHROPIC_API_KEY",
        "CLOUDFLARE_API_TOKEN", "HF_TOKEN", "AGENTIC_OS_CONTROL_TOKEN", "AGENTIC_OS_APPROVAL_SECRET", "REDEVOPS_BOT_TOKEN",
        "PERMISSIONS_KEY", "MISSION_PLANE_TOKEN", "SSH_AUTH_SOCK", "KUBECONFIG", "DOCKER_CONFIG", "TF_VAR_db_password",
    ];

    fn canary(name: &str) -> String {
        format!("canary-{}-{}", name.len(), name.chars().rev().collect::<String>())
    }

    fn parent(extra: &[(&str, &str)]) -> Vec<(OsString, OsString)> {
        let mut p: Vec<(OsString, OsString)> = CANARIES.iter().map(|n| (OsString::from(*n), OsString::from(canary(n)))).collect();
        for (k, v) in [
            ("PATH", "/usr/bin:/bin"), ("HOME", "/home/u"), ("LANG", "C.UTF-8"), ("XDG_STATE_HOME", "/home/u/.state"),
            ("PROJECTS_BASE_PATH", "/x"), ("REDEVOPS_LLM_BASE_URL", "http://127.0.0.1:8000/v1"), ("AGENTIC_OS_PROFILE", "dev"),
            ("OPENAI_API_KEY", "provider-key"), ("HTTPS_PROXY", "http://proxy.invalid:3128"), ("UNRELATED_SETTING", "1"),
            ("LD_PRELOAD", "/tmp/evil.so"), ("DYLD_INSERT_LIBRARIES", "/tmp/evil.dylib"), ("PYTHONPATH", "/tmp/evil"),
        ] {
            p.push((k.into(), v.into()));
        }
        for (k, v) in extra {
            p.push(((*k).into(), (*v).into()));
        }
        p
    }

    fn as_map(env: Vec<(OsString, OsString)>) -> HashMap<String, String> {
        env.into_iter().map(|(k, v)| (k.to_string_lossy().to_string(), v.to_string_lossy().to_string())).collect()
    }

    fn assert_no_canary(env: &HashMap<String, String>, except: &[&str]) {
        for n in CANARIES.iter().filter(|n| !except.contains(n)) {
            assert!(!env.keys().any(|k| k.eq_ignore_ascii_case(n)), "{n} reached the sidecar");
            assert!(!env.values().any(|v| v.contains(&canary(n))), "the value of {n} reached the sidecar");
        }
    }

    #[test]
    fn the_sidecar_gets_the_allowlist_and_none_of_the_planted_secrets() {
        let env = as_map(sidecar_environment(parent(&[])));
        assert_no_canary(&env, &[]);
        for k in ["PATH", "HOME", "LANG", "XDG_STATE_HOME", "PROJECTS_BASE_PATH", "REDEVOPS_LLM_BASE_URL", "AGENTIC_OS_PROFILE", "HTTPS_PROXY"] {
            assert!(env.contains_key(k), "{k} is a setting the sidecar needs");
        }
        assert_eq!(env.get("OPENAI_API_KEY").map(String::as_str), Some("provider-key"), "a listed provider key passes by name");
        for k in ["UNRELATED_SETTING", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "PYTHONPATH"] {
            assert!(!env.contains_key(k), "{k} must not pass");
        }
    }

    #[test]
    fn a_platform_prefix_does_not_carry_a_credential() {
        let env = as_map(sidecar_environment(parent(&[("REDEVOPS_SECRETS_FILE", "/home/u/s.env"), ("PERMISSIONS_KEY_FILE", "/k")])));
        assert!(env.contains_key("REDEVOPS_SECRETS_FILE") && env.contains_key("PERMISSIONS_KEY_FILE"), "paths, not secrets");
        for k in ["AGENTIC_OS_CONTROL_TOKEN", "AGENTIC_OS_APPROVAL_SECRET", "REDEVOPS_BOT_TOKEN", "PERMISSIONS_KEY", "MISSION_PLANE_TOKEN"] {
            assert!(!env.contains_key(k), "{k}");
        }
    }

    #[test]
    fn the_user_setting_adds_names_but_never_a_code_injection_variable() {
        let env = as_map(sidecar_environment(parent(&[(SETTING, "HUBSPOT_API_KEY, UNRELATED_SETTING LD_PRELOAD PYTHONPATH"), ("HUBSPOT_API_KEY", "hs")])));
        assert_eq!(env.get("HUBSPOT_API_KEY").map(String::as_str), Some("hs"), "named on purpose by the user");
        assert_eq!(env.get("UNRELATED_SETTING").map(String::as_str), Some("1"));
        assert!(!env.contains_key("LD_PRELOAD") && !env.contains_key("PYTHONPATH"));
        assert_no_canary(&env, &[]);
    }

    #[test]
    fn the_keepassxc_password_variable_named_by_the_setting_passes() {
        let env = as_map(sidecar_environment(parent(&[(KEEPASSXC_PASSWORD_ENV, "RDO_KP_MASTER"), ("RDO_KP_MASTER", "kp")])));
        assert_eq!(env.get("RDO_KP_MASTER").map(String::as_str), Some("kp"));
        let env = as_map(sidecar_environment(parent(&[(KEEPASSXC_PASSWORD_ENV, "LD_PRELOAD")])));
        assert!(!env.contains_key("LD_PRELOAD"));
    }

    #[test]
    fn names_match_case_insensitively_and_never_twice() {
        let env = sidecar_environment(vec![("Path".into(), "a".into()), ("PATH".into(), "b".into()), ("ld_preload".into(), "x".into())]);
        assert_eq!(env.len(), 1);
        assert!(!looks_like_credential("PROJECTS_BASE_PATH") && looks_like_credential("SALESFORCE_CONSUMER_SECRET"));
        assert!(injects_code("dyld_insert_libraries") && !injects_code("HOME"));
    }

    /// A real child started the way the launcher starts the sidecar reports what it received.
    #[test]
    fn a_real_child_started_like_the_sidecar_sees_no_planted_secret() {
        let (prog, args): (&str, Vec<&str>) = if cfg!(windows) { ("cmd", vec!["/C", "set"]) } else { ("/usr/bin/env", vec![]) };
        let mut p = parent(&[]);
        // the real PATH and system variables, so the child can start
        p.retain(|(k, _)| k != "PATH" && k != "HOME");
        for name in ["PATH", "HOME", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT"] {
            if let Some(v) = std::env::var_os(name) {
                p.push((name.into(), v));
            }
        }
        let out = command_with_parent(prog, p).args(args).output().expect("start the child");
        assert!(out.status.success());
        let text = String::from_utf8_lossy(&out.stdout).to_string();
        let env: HashMap<String, String> = text
            .lines()
            .filter_map(|l| l.split_once('=').map(|(k, v)| (k.to_string(), v.to_string())))
            .collect();
        assert_no_canary(&env, &[]);
        assert!(env.keys().any(|k| k.eq_ignore_ascii_case("PROJECTS_BASE_PATH")));
        assert!(!text.contains("/tmp/evil"));
    }
}
