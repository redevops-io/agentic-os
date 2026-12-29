// The environment the sidecar starts with: named variables, not a copy of the launcher's.
//
// A launcher started from Finder, the Dock, the Start menu or a desktop session inherits whatever that session exported:
// cloud keys, registry tokens, other programs' secrets. The sidecar IS the runtime, so it must receive every variable the
// runtime's own code reads, and nothing else. It is started with `env_clear()` and only:
//
//   1. the base names a process needs (path, home and temporary directories, locale, time zone, XDG directories, the
//      user name, and on Windows the system variables), plus the session-bus address and runtime directory on Linux,
//      which the OS keyring (Secret Service) needs, and the proxy and certificate-authority settings;
//   2. RUNTIME_NAMES: every variable the runtime's code reads (model-provider keys, channel and gateway tokens,
//      integration keys and URLs, Vault, secret-store and platform settings). The list is generated from the Python
//      source by scripts/generate_sidecar_env_names.py into runtime_env_names.txt; tests/test_sidecar_env_names.py fails
//      when the code reads a name the list lacks;
//   3. the names the runtime reads indirectly: the variable REDEVOPS_KEEPASSXC_PASSWORD_ENV names (the KeePassXC master
//      password), every AGENTIC_OS_CHILD_ENV_<TOOL> setting and the names it lists (a tool's extra variables), and every
//      AGENTIC_OS_<TOOL>_CREDENTIALS setting and the variables its `env:` references name;
//   4. the names the user lists in AGENTIC_OS_SIDECAR_ENV (comma- or space-separated), for a variable read through a
//      key reference `env:NAME` or by a tool the runtime starts.
//
// A name that makes a process load other code (LD_*, DYLD_*, PYTHONPATH and the other start-up hooks, NODE_OPTIONS, ...)
// never passes, whatever lists it. Nothing passes because of its prefix or shape: a name the runtime does not read stays
// behind. An allowlist is not isolation: the sidecar runs as the same user and can read that user's files. It closes one
// route, inheritance, by which a session's secrets reached the runtime and every child it starts.

use std::collections::HashSet;
use std::ffi::{OsStr, OsString};
use std::process::Command;

pub const SETTING: &str = "AGENTIC_OS_SIDECAR_ENV";

const BASE_NAMES: &[&str] = &[
    "PATH", "HOME", "TMPDIR", "TMP", "TEMP", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "LC_NUMERIC",
    "LC_TIME", "LC_COLLATE", "LC_MONETARY", "TZ", "USER", "LOGNAME", "USERNAME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
    "XDG_CACHE_HOME", "XDG_STATE_HOME", "PYTHONUTF8", "PYTHONIOENCODING",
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

/// Every variable the runtime's code reads, generated from the source (see the header).
#[cfg(not(feature = "mas"))]
pub const RUNTIME_NAMES: &str = include_str!("runtime_env_names.txt");
/// The Mac App Store build's list: the same, without the names the generator's NOT_IN_THE_STORE leaves out for a stated reason
/// (the container-engine socket setting, which the sandboxed Store sidecar cannot use). The Store bundle check launcher.no_docker
/// (packaging/macos/mas_bundle.py) refuses such bytes anywhere in this executable, and this list is compiled in.
#[cfg(feature = "mas")]
pub const RUNTIME_NAMES: &str = include_str!("runtime_env_names_mas.txt");

const KEEPASSXC_PASSWORD_ENV: &str = "REDEVOPS_KEEPASSXC_PASSWORD_ENV";
const CHILD_ENV_PREFIX: &str = "AGENTIC_OS_CHILD_ENV_";
const CREDENTIALS_PREFIX: &str = "AGENTIC_OS_";
const CREDENTIALS_SUFFIX: &str = "_CREDENTIALS";

/// The names in RUNTIME_NAMES (comment and blank lines skipped).
pub fn runtime_names() -> impl Iterator<Item = &'static str> {
    RUNTIME_NAMES.lines().map(str::trim).filter(|l| !l.is_empty() && !l.starts_with('#'))
}

/// A name that makes a process load or run code it was not asked to: never passed, whatever lists it.
pub fn injects_code(name: &str) -> bool {
    let n = name.to_ascii_uppercase();
    if n == "PYTHONUTF8" || n == "PYTHONIOENCODING" {
        return false; // text encoding only
    }
    const PREFIXES: &[&str] = &["LD_", "DYLD_", "PYTHON", "BASH_FUNC_", "GIT_CONFIG"];
    const NAMES: &[&str] = &[
        "NODE_OPTIONS", "NODE_PATH", "BASH_ENV", "ENV", "ZDOTDIR", "PROMPT_COMMAND", "SHELLOPTS", "BASHOPTS", "PERL5OPT",
        "PERL5LIB", "PERLLIB", "RUBYOPT", "RUBYLIB", "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "JDK_JAVA_OPTIONS", "CLASSPATH",
        "GIT_SSH", "GIT_SSH_COMMAND", "GIT_EXEC_PATH", "GIT_PROXY_COMMAND", "EDITOR", "VISUAL", "PAGER", "LESSOPEN",
        "LESSCLOSE", "IFS",
    ];
    PREFIXES.iter().any(|p| n.starts_with(p)) || NAMES.contains(&n.as_str())
}

/// Development-only switches the runtime reads but a packaged sidecar must never receive, whatever lists them (the generated
/// list, AGENTIC_OS_SIDECAR_ENV, a child-env or credentials setting). AGENTIC_OS_DEV_WILDCARD_GRANTS would let a mission
/// granted '*' run every capability; the runtime also refuses to start with it in a packaged build or the production profile.
pub const NEVER_FORWARDED: &[&str] = &["AGENTIC_OS_DEV_WILDCARD_GRANTS"];

/// Settings of the Mac App Store build only. The Store launcher (feature `mas`) passes them; every other build never does, whatever
/// lists them, so a session variable cannot open the stable agent port in the Developer ID, Windows or Linux app (they connect
/// agents through their token file), nor mark their sidecar as the Store distribution (AGENTIC_OS_DISTRIBUTION: the Store sidecar
/// sets it itself, in its PyInstaller runtime hook). The generated list leaves them out (scripts/generate_sidecar_env_names.py STORE_ONLY).
pub const STORE_ONLY: &[&str] = &["AGENTIC_OS_AGENT_PORTS", "AGENTIC_OS_DISTRIBUTION"];

fn store_only(name: &str) -> bool {
    STORE_ONLY.iter().any(|n| n.eq_ignore_ascii_case(name.trim()))
}

/// A name the sidecar never receives: code-injection variables, the development-only switches, and outside the Store build the
/// Store-only settings.
pub fn never_forwarded(name: &str) -> bool {
    injects_code(name) || NEVER_FORWARDED.iter().any(|n| n.eq_ignore_ascii_case(name.trim())) || (!cfg!(feature = "mas") && store_only(name))
}

fn split_names(value: &OsStr) -> Vec<String> {
    value
        .to_string_lossy()
        .split(|c: char| c == ',' || c.is_whitespace())
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string())
        .collect()
}

/// The variables an AGENTIC_OS_<TOOL>_CREDENTIALS setting reads from this environment: `NAME=env:SOURCE` gives SOURCE.
fn env_reference_sources(value: &OsStr) -> Vec<String> {
    split_names(value)
        .into_iter()
        .filter_map(|item| item.split_once('=').map(|(_, r)| r.to_string()))
        .filter_map(|r| r.strip_prefix("env:").map(|s| s.to_string()))
        .collect()
}

/// The sidecar's environment, from the parent's variables. Pure: the tests give it a planted parent.
pub fn sidecar_environment<I>(parent: I) -> Vec<(OsString, OsString)>
where
    I: IntoIterator<Item = (OsString, OsString)>,
{
    let parent: Vec<(OsString, OsString)> = parent.into_iter().collect();
    let mut named: HashSet<String> = HashSet::new();
    let store = if cfg!(feature = "mas") { STORE_ONLY } else { &[] };
    for n in BASE_NAMES.iter().chain(PLATFORM_NAMES).chain(NETWORK_NAMES).chain(store).copied().chain(runtime_names()) {
        named.insert(n.to_ascii_uppercase());
    }
    let add = |n: &str, named: &mut HashSet<String>| {
        let n = n.trim();
        if !n.is_empty() && !never_forwarded(n) {
            named.insert(n.to_ascii_uppercase());
        }
    };
    for (k, v) in &parent {
        let upper = k.to_string_lossy().to_ascii_uppercase();
        if upper == KEEPASSXC_PASSWORD_ENV {
            add(&v.to_string_lossy(), &mut named);
        } else if upper == SETTING || upper.starts_with(CHILD_ENV_PREFIX) {
            add(&upper, &mut named);
            for n in split_names(v) {
                add(&n, &mut named);
            }
        } else if upper.starts_with(CREDENTIALS_PREFIX) && upper.ends_with(CREDENTIALS_SUFFIX) {
            add(&upper, &mut named);
            for n in env_reference_sources(v) {
                add(&n, &mut named);
            }
        }
    }
    let mut out: Vec<(OsString, OsString)> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    for (k, v) in &parent {
        let name = k.to_string_lossy().to_string();
        let upper = name.to_ascii_uppercase();
        if name.is_empty() || name.contains('=') || seen.contains(&upper) || never_forwarded(&name) {
            continue;
        }
        if named.contains(&upper) {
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

    /// Credentials of the user's session that the runtime does not read: none may reach it.
    const CANARIES: &[&str] = &[
        "AWS_SECRET_ACCESS_KEY", "AWS_ACCESS_KEY_ID", "GITHUB_TOKEN", "GHCR_TOKEN", "STRIPE_SECRET_KEY", "ANTHROPIC_API_KEY",
        "CLOUDFLARE_API_TOKEN", "HF_TOKEN", "SSH_AUTH_SOCK", "KUBECONFIG", "DOCKER_CONFIG", "TF_VAR_db_password",
        "NPM_TOKEN", "AZURE_CLIENT_SECRET",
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

    fn env_of(pairs: &[(&str, &str)]) -> HashMap<String, String> {
        as_map(sidecar_environment(pairs.iter().map(|(k, v)| (OsString::from(*k), OsString::from(*v))).collect::<Vec<_>>()))
    }

    fn assert_no_canary(env: &HashMap<String, String>) {
        for n in CANARIES {
            assert!(!env.keys().any(|k| k.eq_ignore_ascii_case(n)), "{n} reached the sidecar");
            assert!(!env.values().any(|v| v.contains(&canary(n))), "the value of {n} reached the sidecar");
        }
    }

    #[test]
    fn the_sidecar_gets_the_allowlist_and_none_of_the_planted_secrets() {
        let env = as_map(sidecar_environment(parent(&[])));
        assert_no_canary(&env);
        for k in ["PATH", "HOME", "LANG", "XDG_STATE_HOME", "PROJECTS_BASE_PATH", "REDEVOPS_LLM_BASE_URL", "AGENTIC_OS_PROFILE", "HTTPS_PROXY"] {
            assert!(env.contains_key(k), "{k} is a setting the sidecar needs");
        }
        assert_eq!(env.get("OPENAI_API_KEY").map(String::as_str), Some("provider-key"));
        for k in ["UNRELATED_SETTING", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "PYTHONPATH"] {
            assert!(!env.contains_key(k), "{k} must not pass");
        }
    }

    /// Review F-1045-1/2: every variable the runtime reads reaches it: model-provider keys of the first-run choice,
    /// channel and gateway tokens, the permissions key, integration keys and URLs, Vault.
    #[test]
    fn every_variable_the_runtime_reads_passes() {
        for k in [
            "GROQ_API_KEY", "CEREBRAS_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY", "XAI_API_KEY", "OPENAI_API_KEY",
            "AGENTIC_OS_SLACK_BOT_TOKEN", "AGENTIC_OS_DISCORD_BOT_TOKEN", "AGENTIC_OS_TELEGRAM_TOKEN", "AGENTIC_OS_TWILIO_AUTH_TOKEN",
            "REDEVOPS_BOT_TOKEN", "AGENT_GATEWAY_TOKEN", "MISSION_PLANE_TOKEN", "MISSION_PLANE_URL", "PERMISSIONS_KEY",
            "PERMISSIONS_ADMIN_KEY", "AGENTIC_OS_SERVICE_TOKENS", "HUBSPOT_API_KEY", "TWENTY_BASE_URL", "TWENTY_API_KEY",
            "ERPNEXT_URL", "VAULT_ADDR", "VAULT_TOKEN", "VAULT_MOUNT", "KEEPASSXC_CLI", "REDEVOPS_SECRET_MASTER_KEY",
            "REDEVOPS_SECRETS_FILE",
        ] {
            assert!(env_of(&[(k, "synthetic")]).contains_key(k), "{k} is read by the runtime but dropped");
        }
    }

    /// Review F-1045-3: nothing passes by its prefix or shape; a platform-looking name the runtime does not read stays.
    #[test]
    fn platform_prefixed_names_the_runtime_does_not_read_do_not_pass() {
        for k in ["AGENTIC_OS_AUTH_HEADER", "PROJECTS_SESSION", "REDEVOPS_PGPASSFILE", "RDO_JWT", "SIDEKICK_BEARER",
                  "AGENTIC_OS_SERVICE_KEYS", "MISSION_HMAC"] {
            assert!(!env_of(&[(k, "synthetic")]).contains_key(k), "{k} passed to the sidecar");
        }
    }

    #[test]
    fn the_user_setting_adds_names_but_never_a_code_injection_variable() {
        let env = as_map(sidecar_environment(parent(&[(SETTING, "MY_KEY_REF_SOURCE, UNRELATED_SETTING LD_PRELOAD PYTHONPATH"), ("MY_KEY_REF_SOURCE", "k")])));
        assert_eq!(env.get("MY_KEY_REF_SOURCE").map(String::as_str), Some("k"), "named on purpose by the user");
        assert_eq!(env.get("UNRELATED_SETTING").map(String::as_str), Some("1"));
        assert!(!env.contains_key("LD_PRELOAD") && !env.contains_key("PYTHONPATH"));
        assert_no_canary(&env);
    }

    #[test]
    fn indirect_reads_pass_keepassxc_child_env_and_operator_credentials() {
        let env = as_map(sidecar_environment(parent(&[
            (KEEPASSXC_PASSWORD_ENV, "RDO_KP_MASTER"), ("RDO_KP_MASTER", "kp"),
            ("AGENTIC_OS_CHILD_ENV_SOFFICE", "FONTCONFIG_FILE LD_PRELOAD"), ("FONTCONFIG_FILE", "/etc/fonts/x.conf"),
            ("AGENTIC_OS_INFRA_CREDENTIALS", "AWS_SECRET_ACCESS_KEY=env:RDO_INFRA_KEY_SRC,X=keepassxc:R/x"), ("RDO_INFRA_KEY_SRC", "named"),
        ])));
        assert_eq!(env.get("RDO_KP_MASTER").map(String::as_str), Some("kp"));
        assert!(env.contains_key("AGENTIC_OS_CHILD_ENV_SOFFICE") && env.contains_key("FONTCONFIG_FILE"));
        assert!(env.contains_key("AGENTIC_OS_INFRA_CREDENTIALS"));
        assert_eq!(env.get("RDO_INFRA_KEY_SRC").map(String::as_str), Some("named"), "the env: source the setting names");
        assert!(!env.contains_key("AWS_SECRET_ACCESS_KEY"), "the target name is not read from the session");
        assert!(!env.contains_key("LD_PRELOAD"));
        assert!(!env_of(&[(KEEPASSXC_PASSWORD_ENV, "LD_PRELOAD"), ("LD_PRELOAD", "x")]).contains_key("LD_PRELOAD"));
    }

    #[test]
    fn names_match_case_insensitively_and_never_twice() {
        let env = sidecar_environment(vec![("Path".into(), "a".into()), ("PATH".into(), "b".into()), ("ld_preload".into(), "x".into())]);
        assert_eq!(env.len(), 1);
        assert!(injects_code("dyld_insert_libraries") && !injects_code("HOME") && !injects_code("PYTHONUTF8"));
        // review: Windows-style mixed case smuggles neither a credential nor an injection variable
        let env = env_of(&[("Github_Token", "x"), ("ld_preload", "x"), ("Path", "p"), ("PyThOnPaTh", "x")]);
        assert_eq!(env.len(), 1, "{env:?}");
    }

    /// The development wildcard opt-in never reaches a packaged sidecar, by any of the routes that add names.
    #[test]
    fn the_dev_wildcard_opt_in_never_reaches_the_sidecar() {
        let name = "AGENTIC_OS_DEV_WILDCARD_GRANTS";
        assert!(!runtime_names().any(|n| n.eq_ignore_ascii_case(name)), "the generated list must not hold {name}");
        for extra in [
            vec![(name, "1")],
            vec![(SETTING, name), (name, "1")],
            vec![("AGENTIC_OS_CHILD_ENV_TOOL", "agentic_os_dev_wildcard_grants"), ("agentic_os_dev_wildcard_grants", "1")],
            vec![("AGENTIC_OS_X_CREDENTIALS", "K=env:AGENTIC_OS_DEV_WILDCARD_GRANTS"), (name, "1")],
            vec![(KEEPASSXC_PASSWORD_ENV, name), (name, "1")],
        ] {
            let env = as_map(sidecar_environment(parent(&extra)));
            assert!(!env.keys().any(|k| k.eq_ignore_ascii_case(name)), "{name} reached the sidecar via {extra:?}");
        }
    }

    /// The stable agent port setting reaches the sidecar in the Store build only (review F6 of #1154), by any route that adds names.
    #[test]
    fn the_agent_port_setting_passes_in_the_store_build_only() {
        let name = "AGENTIC_OS_AGENT_PORTS";
        assert!(!runtime_names().any(|n| n.eq_ignore_ascii_case(name)), "the generated list must not hold {name}");
        for extra in [vec![(name, "50001")], vec![(SETTING, name), (name, "50001")], vec![("AGENTIC_OS_CHILD_ENV_TOOL", name), (name, "50001")]] {
            let env = as_map(sidecar_environment(parent(&extra)));
            assert_eq!(env.get(name).is_some(), cfg!(feature = "mas"), "{name} via {extra:?}");
        }
    }

    /// The distribution marker reaches the sidecar in the Store build only, by any route that adds names: a session variable cannot
    /// mark another build's sidecar as the Store distribution.
    #[test]
    fn the_distribution_marker_passes_in_the_store_build_only() {
        let name = "AGENTIC_OS_DISTRIBUTION";
        assert!(!runtime_names().any(|n| n.eq_ignore_ascii_case(name)), "the generated list must not hold {name}");
        for extra in [vec![(name, "mas")], vec![(SETTING, name), (name, "mas")], vec![("AGENTIC_OS_CHILD_ENV_TOOL", name), (name, "mas")]] {
            let env = as_map(sidecar_environment(parent(&extra)));
            assert_eq!(env.get(name).is_some(), cfg!(feature = "mas"), "{name} via {extra:?}");
        }
    }

    #[test]
    fn the_generated_list_holds_no_injection_variable() {
        for n in runtime_names() {
            assert!(!injects_code(n), "{n}");
        }
        assert!(runtime_names().count() > 100);
    }

    /// The container-engine setting is in every build's list but the Store build's: the Store bundle check launcher.no_docker
    /// refuses those bytes anywhere in the Store launcher, and the sandboxed Store sidecar cannot reach an engine socket. A person
    /// can still name it in AGENTIC_OS_SIDECAR_ENV there.
    #[test]
    fn the_container_engine_setting_is_left_out_of_the_store_list_only() {
        let name = "DOCKER_HOST";
        let session = [(name, "unix:///var/run/docker.sock")];
        assert_eq!(runtime_names().any(|n| n == name), !cfg!(feature = "mas"));
        assert_eq!(as_map(sidecar_environment(parent(&session))).contains_key(name), !cfg!(feature = "mas"));
        let named = [(SETTING, name), session[0]];
        assert!(as_map(sidecar_environment(parent(&named))).contains_key(name), "named in {SETTING}");
        if cfg!(feature = "mas") {
            assert!(!RUNTIME_NAMES.to_ascii_lowercase().contains("docker"), "the Store list must not hold the bytes launcher.no_docker refuses");
        }
    }

    /// A real child started the way the launcher starts the sidecar reports what it received.
    #[test]
    fn a_real_child_started_like_the_sidecar_sees_no_planted_secret() {
        let (prog, args): (&str, Vec<&str>) = if cfg!(windows) { ("cmd", vec!["/C", "set"]) } else { ("/usr/bin/env", vec![]) };
        let mut p = parent(&[]);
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
        assert_no_canary(&env);
        assert!(env.keys().any(|k| k.eq_ignore_ascii_case("PROJECTS_BASE_PATH")));
        assert!(!text.contains("/tmp/evil"));
    }
}
