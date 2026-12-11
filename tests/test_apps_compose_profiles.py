"""Static guard for deploy/apps/compose.yml's Compose `profiles:` scheme (the first use of profiles in this repo,
see the compose file's own "PROFILES" header comment). No Docker, no network: pure YAML-structure checks that
`docker compose --profile <agent> up -d` can only ever start that one agent's own services, never a neighbor's,
and that the always-on services (caddy, projects-console) stay valid regardless of which profiles are active.
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = yaml.safe_load((ROOT / "deploy" / "apps" / "compose.yml").read_text(encoding="utf-8"))
SERVICES = COMPOSE["services"]

ALWAYS_ON = {"caddy", "projects-console", "projects"}     # `projects` (the dashboards) came from main, always on

# profile name -> the service it's named after (three of the six services carry a "-agent" suffix the profile drops)
AGENT_SERVICE = {
    "revenue": "revenue-agent",
    "intelligence": "intelligence-agent",
    "content": "content-agent",
    "finance": "finance-agent",
    "customer-success": "customer-success",
    "security-compliance": "security-compliance",
}
AGENTS = set(AGENT_SERVICE)              # profile names
AGENT_SVC_NAMES = set(AGENT_SERVICE.values())   # the services those profiles belong to


def profiles_of(name: str) -> set[str]:
    return set(SERVICES[name].get("profiles") or [])


def depends_on_names(name: str) -> set[str]:
    dep = SERVICES[name].get("depends_on") or {}
    return set(dep) if isinstance(dep, dict) else set(dep)


def test_every_service_is_either_always_on_or_profiled_with_a_known_agent_name():
    for name, svc in SERVICES.items():
        profiles = set(svc.get("profiles") or [])
        if name in ALWAYS_ON:
            assert not profiles, f"{name} is meant to be always-on; remove its profiles key"
        else:
            assert profiles, f"{name} has no profiles key and is not in ALWAYS_ON - every other service must be profiled"
            assert profiles <= AGENTS, f"{name}: profile(s) {profiles - AGENTS} are not a known profile name"


def test_each_domain_agent_carries_exactly_its_own_profile():
    for profile, svc_name in AGENT_SERVICE.items():
        assert svc_name in SERVICES, f"no service named {svc_name!r} for profile {profile!r}"
        assert profiles_of(svc_name) == {profile}, f"{svc_name}: profiles must be exactly {{{profile!r}}}"


def test_every_agent_dependency_carries_a_profile_superset_of_the_agents_own():
    """Activating an agent's profile must always bring in everything that agent depends_on."""
    for profile, svc_name in AGENT_SERVICE.items():
        for dep in depends_on_names(svc_name):
            if dep in ALWAYS_ON:
                continue   # always-on dependencies need no profile check - they run regardless
            dep_profiles = profiles_of(dep)
            assert {profile} <= dep_profiles, (
                f"{svc_name} depends_on {dep!r}, but {dep!r}'s profiles {dep_profiles} do not cover "
                f"{svc_name}'s own profile {{{profile!r}}} - activating {profile} alone would not start {dep}"
            )


def test_oss_core_services_carry_no_profile_outside_the_dependents_that_need_them():
    """The inverse check: every profile an OSS-core service carries must belong to an agent that actually depends on it
    (directly, or via another profiled service in the same profile - e.g. twenty-db via twenty), so selecting one
    agent's profile never silently drags in a core nobody in that profile needs."""
    agent_deps: dict[str, set[str]] = {profile: depends_on_names(svc) for profile, svc in AGENT_SERVICE.items()}
    other_services = [s for s in SERVICES if s not in ALWAYS_ON and s not in AGENT_SVC_NAMES]
    for name in other_services:
        for p in profiles_of(name):
            depended_directly = name in agent_deps.get(p, set())
            depended_transitively = any(
                name in depends_on_names(other) and p in profiles_of(other)
                for other in other_services
                if other != name
            )
            assert depended_directly or depended_transitively, (
                f"{name}: carries profile {p!r} but no service in that profile depends on it (directly or transitively)"
            )


def test_projects_console_tolerates_any_subset_of_agent_profiles():
    """projects-console (always-on) must use the long-form depends_on with required: false for every profiled
    agent - the short list form makes `docker compose config` refuse the whole project unless every agent's
    profile is active (confirmed: this is a real `docker compose` validation error, not a style preference)."""
    dep = SERVICES["projects-console"]["depends_on"]
    assert isinstance(dep, dict), "projects-console must use the long-form depends_on mapping, not a plain list"
    for profile, svc_name in AGENT_SERVICE.items():
        assert svc_name in dep, f"projects-console must depend on {svc_name} (profile {profile!r})"
        assert dep[svc_name].get("required") is False, f"projects-console's dependency on {svc_name} must set required: false"


def test_no_seventh_profile_or_stray_agent_name_slipped_in():
    all_profiles: set[str] = set()
    for svc in SERVICES.values():
        all_profiles |= set(svc.get("profiles") or [])
    assert all_profiles == AGENTS, f"profiles in use {all_profiles} must equal exactly the 6 known agents {AGENTS}"


# --- the profile, the revenue agent's state, and the registry wording (2026-12-11) ---------------------------------
# The agent and console images exit 64 on an empty AGENTIC_OS_PROFILE (a profile is never assumed). The file used to
# pass it through as `${AGENTIC_OS_PROFILE:-}` with no line in .env.example, so a fresh pull of `stable` through the
# shipped settings could not start. These pin the fix: required in the file, supplied by the Apps screen's `.env`.
import re  # noqa: E402

ENV_EXAMPLE = (ROOT / "deploy" / "apps" / ".env.example").read_text(encoding="utf-8")
COMPOSE_TEXT = (ROOT / "deploy" / "apps" / "compose.yml").read_text(encoding="utf-8")
LAUNCHER = (ROOT / "deploy" / "launcher" / "src-tauri" / "src" / "main.rs").read_text(encoding="utf-8")
PROFILES = {"production", "development", "test"}
PROFILED_IMAGES = sorted(AGENT_SVC_NAMES | {"projects-console"})   # every image built with the strict entrypoint


def env_entry(service: str, key: str) -> str:
    for item in SERVICES[service].get("environment") or []:
        k, _, v = item.partition("=")
        if k == key:
            return v
    raise AssertionError(f"{service} has no {key} entry")


def interpolate(value: str, env: dict[str, str]) -> str:
    """The two forms this entry can take: `${V:?message}` (fails on unset or empty) and `${V:-default}`."""
    m = re.fullmatch(r"\$\{(\w+):([?-])([^}]*)\}", value)
    if not m:
        return value
    name, op, arg = m.groups()
    got = env.get(name, "")
    if got:
        return got
    if op == "?":
        raise ValueError(arg)
    return arg


def launcher_default_profile() -> str:
    m = re.search(r'\("AGENTIC_OS_PROFILE", EnvFill::Fixed\("(\w+)"\)\)', LAUNCHER)
    assert m, "main.rs's APPS_REQUIRED_ENV must give AGENTIC_OS_PROFILE a fixed value"
    return m.group(1)


def launcher_required_keys() -> set[str]:
    m = re.search(r"const APPS_REQUIRED_ENV: &\[\(&str, EnvFill\)\] = &\[(.*?)\];", LAUNCHER, re.S)
    assert m, "main.rs must define APPS_REQUIRED_ENV"
    return set(re.findall(r'\("(\w+)", EnvFill::', m.group(1)))


def test_every_profiled_image_requires_the_profile_instead_of_defaulting_it():
    for svc in PROFILED_IMAGES:
        value = env_entry(svc, "AGENTIC_OS_PROFILE")
        assert value.startswith("${AGENTIC_OS_PROFILE:?"), f"{svc}: AGENTIC_OS_PROFILE must be required (`:?`), got {value!r}"
        try:
            interpolate(value, {"AGENTIC_OS_PROFILE": ""})
        except ValueError as e:
            assert "production, development or test" in str(e), f"{svc}: the message must name the choices"
        else:
            raise AssertionError(f"{svc}: an empty profile must not render")


def test_the_launcher_generated_env_renders_a_valid_profile_for_every_agent():
    lines = [line for line in ENV_EXAMPLE.splitlines() if line.startswith("AGENTIC_OS_PROFILE=")]
    assert lines == ["AGENTIC_OS_PROFILE="], ".env.example must carry exactly one empty AGENTIC_OS_PROFILE= line for the launcher to fill"
    profile = launcher_default_profile()
    assert profile in PROFILES
    for svc in PROFILED_IMAGES:
        assert interpolate(env_entry(svc, "AGENTIC_OS_PROFILE"), {"AGENTIC_OS_PROFILE": profile}) == profile
    # and an existing .env from an earlier launcher (no line at all) is migrated, not left to fail
    assert "if let Some(updated) = env_with_required(&current, &mut random_hex)" in LAUNCHER


def test_the_launcher_fills_every_key_the_compose_file_refuses_to_render_without():
    """The Apps screen has no terminal for bootstrap-secrets: every `${KEY:?...}` in compose.yml must be in the
    launcher's APPS_REQUIRED_ENV, or Compose refuses even `ps` (found 2026-12-11: five were missing since the database
    passwords lost their defaults and Projects joined the file). Also the reverse, so the table carries nothing stale."""
    required = set(re.findall(r"\$\{(\w+):\?", COMPOSE_TEXT))
    assert required == launcher_required_keys(), (
        f"missing from APPS_REQUIRED_ENV: {sorted(required - launcher_required_keys())}; "
        f"not required by compose.yml: {sorted(launcher_required_keys() - required)}"
    )
    for line in ENV_EXAMPLE.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in required:
            assert value == "", f".env.example must leave {key} empty (generated per installation, never a shared default)"


def test_revenue_agent_keeps_its_state_on_a_declared_named_volume():
    mounts = SERVICES["revenue-agent"].get("volumes") or []
    state = [m for m in mounts if isinstance(m, str) and m.endswith(":/data/outreach-state")]
    assert len(state) == 1, "revenue-agent must mount one volume at /data/outreach-state (suppression list, send ledger, approvals)"
    name = state[0].split(":", 1)[0]
    assert not name.startswith((".", "/")), "the state volume must be a named volume, not a bind mount"
    assert name in (COMPOSE.get("volumes") or {}), f"{name} must be declared under the top-level volumes:"
    assert env_entry("revenue-agent", "AGENTIC_OS_REPLAY_DB").startswith("/data/outreach-state/"), \
        "the production profile needs the replay store on durable storage: keep it on the state volume"
    assert "REVENUE_STATE_REQUIRE_EXISTING" not in COMPOSE_TEXT, "a fresh install starts with an empty volume"


def test_no_text_says_the_agent_images_are_public_or_need_no_login():
    for name, text in (("compose.yml", COMPOSE_TEXT), (".env.example", ENV_EXAMPLE)):
        lowered = text.lower()
        assert "no login required" not in lowered and "no login needed" not in lowered, f"{name}: the agent images are private"
        assert "docker login ghcr.io" in text, f"{name}: must say a registry login is needed"
    assert "PUBLIC images on GHCR" not in COMPOSE_TEXT


def test_every_file_the_compose_mounts_is_staged_into_the_snap():
    """The snap runs compose.yml from its read-only $SNAP/apps, so a relative bind source that is not staged there makes
    Docker try to create it on a read-only file system and the whole `up` fails (found 2026-12-11 in a real confined
    run: ./dashboards.yaml for the always-on Projects service)."""
    snapcraft = (ROOT / "snap" / "snapcraft.yaml").read_text(encoding="utf-8")
    sources = set()
    for svc in SERVICES.values():
        for m in svc.get("volumes") or []:
            if isinstance(m, str) and m.startswith("./"):
                sources.add(m.split(":", 1)[0][2:])
    assert sources, "expected relative bind mounts (Caddyfile, dashboards.yaml)"
    for name in sorted(sources):
        assert f'"$CRAFT_PART_SRC/deploy/apps/{name}" "$CRAFT_PART_INSTALL/apps/{name}"' in snapcraft, f"{name} is not staged into $SNAP/apps"
