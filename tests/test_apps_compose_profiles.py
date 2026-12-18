"""Static guard for deploy/apps/compose.yml, the public community suite (see the compose file's own header). No Docker,
no network: YAML-structure checks that

- `--profile <suite>` starts that suite's image and exactly the cores its apps act through (the `x-suites` table, which
  is checked against agentic_os/suites.py and each app's manifest), and `--profile workflows` the four workflow templates;
- every port is on loopback, every third-party image is pinned by digest, and every first-party image is public;
- the Linux snap's Apps screen keeps working: the launcher fills every key the file refuses to render without, and every
  file the compose mounts is staged into the snap.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
APPS_DIR = ROOT / "deploy" / "apps"
COMPOSE_TEXT = (APPS_DIR / "compose.yml").read_text(encoding="utf-8")
COMPOSE = yaml.safe_load(COMPOSE_TEXT)
SERVICES = COMPOSE["services"]
X_SUITES: dict[str, list[str]] = COMPOSE["x-suites"]
ENV_EXAMPLE = (APPS_DIR / ".env.example").read_text(encoding="utf-8")
LAUNCHER = (ROOT / "deploy" / "launcher" / "src-tauri" / "src" / "main.rs").read_text(encoding="utf-8")

ALWAYS_ON = {"projects"}
SUITE_NAMES = ["revenue", "intelligence", "finance", "customer-success", "content", "security-compliance"]
PROFILES = set(SUITE_NAMES) | {"workflows"}
WORKFLOW_SUITES = {"revenue", "finance", "customer-success"}
# cores an app declares that this file does not run: host-level tools, optional (README "What is not included")
NOT_RUN_HERE = {"openscap", "crowdsec"}
# each core's services, by name prefix
CORE_PREFIX = {
    "erpnext": "erpnext", "twenty": "twenty", "chatwoot": "chatwoot", "lago": "lago", "listmonk": "listmonk",
    "changedetection": "changedetection", "metabase": "metabase", "umami": "umami", "postiz": "postiz",
}


def profiles_of(name: str) -> set[str]:
    return set(SERVICES[name].get("profiles") or [])


def core_services(core: str) -> list[str]:
    return [n for n in SERVICES if n == CORE_PREFIX[core] or n.startswith(CORE_PREFIX[core] + "-")]


def depends_on_names(name: str) -> set[str]:
    dep = SERVICES[name].get("depends_on") or {}
    return set(dep) if isinstance(dep, dict) else set(dep)


def test_the_suites_are_the_kernels_domain_suites():
    """The suite list comes from agentic_os/suites.py: a new suite there needs a service here."""
    from agentic_os.suites import DOMAIN_SUITES
    assert sorted(s.name for s in DOMAIN_SUITES) == sorted(SUITE_NAMES)
    for suite in SUITE_NAMES:
        assert f"suite-{suite}" in SERVICES


def test_x_suites_lists_every_core_the_apps_of_each_suite_act_through():
    from agentic_os.suites import DOMAIN_SUITES
    assert set(X_SUITES) == PROFILES
    for suite, apps in ((s.name, s.apps) for s in DOMAIN_SUITES):
        needed = set()
        for app in apps:
            manifest = (ROOT / "apps" / app / "manifest.py").read_text(encoding="utf-8")
            needed |= set(re.findall(r'CoreRequirement\("([a-z_-]+)"', manifest))
        missing = needed - NOT_RUN_HERE - set(X_SUITES[suite])
        assert not missing, f"{suite}: the apps need {sorted(missing)}"


def test_the_workflows_profile_covers_the_four_templates():
    cores = set(X_SUITES["workflows"])
    assert {"twenty", "listmonk", "chatwoot"} <= cores          # lead to follow-up
    assert {"lago", "erpnext", "twenty", "chatwoot"} <= cores   # overdue invoice
    assert {"chatwoot", "twenty", "erpnext"} <= cores           # support escalation
    assert {"erpnext"} <= cores                                 # payment correction
    assert {s for s in SUITE_NAMES if "workflows" in profiles_of(f"suite-{s}")} == WORKFLOW_SUITES


def test_the_bootstrap_reads_the_same_table():
    """suite.sh's bootstrap cannot parse compose YAML without a dependency: it reads bootstrap/suites.json, kept equal."""
    table = json.loads((APPS_DIR / "bootstrap" / "suites.json").read_text(encoding="utf-8"))
    assert {k: v for k, v in table.items() if not k.startswith("_")} == X_SUITES
    assert set(table["_workflow_suites"]) == WORKFLOW_SUITES


def test_every_service_is_always_on_or_profiled_with_known_names():
    for name, svc in SERVICES.items():
        profiles = set(svc.get("profiles") or [])
        if name in ALWAYS_ON:
            assert not profiles, f"{name} is always on; remove its profiles key"
        else:
            assert profiles, f"{name} has no profiles key and is not always on"
            assert profiles <= PROFILES, f"{name}: unknown profile(s) {profiles - PROFILES}"


def test_each_suite_carries_its_own_profile_and_workflows_only_where_a_template_needs_it():
    for suite in SUITE_NAMES:
        expected = {suite} | ({"workflows"} if suite in WORKFLOW_SUITES else set())
        assert profiles_of(f"suite-{suite}") == expected


def test_each_core_runs_in_exactly_the_profiles_that_need_it():
    """`--profile p` starts every core of p and no core p does not need."""
    for core in CORE_PREFIX:
        expected = {p for p, cores in X_SUITES.items() if core in cores}
        names = core_services(core)
        assert names, f"no service for core {core}"
        for name in names:
            assert profiles_of(name) == expected, f"{name}: profiles {profiles_of(name)} != {expected}"


def test_every_dependency_is_started_by_the_same_profiles():
    for name in SERVICES:
        for dep in depends_on_names(name):
            if dep in ALWAYS_ON:
                continue
            assert profiles_of(name) <= profiles_of(dep), f"{name} depends on {dep}, which some of its profiles do not start"


def test_every_port_is_published_on_loopback_by_default():
    for name, svc in SERVICES.items():
        for port in svc.get("ports") or []:
            assert isinstance(port, str) and port.startswith("${AOS_BIND_ADDR:-127.0.0.1}:"), f"{name}: {port!r}"


def test_third_party_images_are_pinned_by_digest_and_suite_images_are_the_public_ones():
    for name, svc in SERVICES.items():
        image = svc["image"]
        if name.startswith("suite-"):
            suite = name.removeprefix("suite-")
            assert image == f"${{SUITE_REGISTRY:-ghcr.io/redevops-io}}/rails-suite-{suite}:${{SUITE_VERSION:-0.8.6}}", name
        else:
            assert re.search(r"@sha256:[0-9a-f]{64}$", image), f"{name}: {image} is not pinned by digest"


def test_long_running_services_have_a_memory_limit():
    for name, svc in SERVICES.items():
        if svc.get("restart") != "no":
            assert svc.get("mem_limit"), f"{name} has no mem_limit (README RAM tiers)"


def test_published_services_have_a_healthcheck():
    """suite.sh waits on health, not on a fixed sleep."""
    for name, svc in SERVICES.items():
        if svc.get("ports"):
            assert svc.get("healthcheck"), f"{name} publishes a port but has no healthcheck"


def test_the_public_suite_path_check_passes():
    import subprocess
    import sys
    done = subprocess.run([sys.executable, "-I", str(ROOT / "scripts" / "check_suite_public.py"), "--deploy"],
                          capture_output=True, text=True, cwd=ROOT)
    assert done.returncode == 0, done.stdout + done.stderr


def test_no_text_asks_for_a_registry_login():
    """Everything in the suite path is public: a login instruction would be wrong, and a stored login can break a pull."""
    for name, text in (("compose.yml", COMPOSE_TEXT), (".env.example", ENV_EXAMPLE),
                       ("README.md", (APPS_DIR / "README.md").read_text(encoding="utf-8"))):
        assert "docker login" not in text, f"{name}: the suite images are public"


# --- the profile and the Linux snap's Apps screen ----------------------------------------------------------------------
# The suite images exit on an empty AGENTIC_OS_PROFILE (a profile is never assumed). The launcher writes the Apps
# screen's .env: it must fill every key compose.yml refuses to render without.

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


def test_every_suite_requires_the_profile_instead_of_defaulting_it():
    for suite in SUITE_NAMES:
        value = SERVICES[f"suite-{suite}"]["environment"]["AGENTIC_OS_PROFILE"]
        assert value.startswith("${AGENTIC_OS_PROFILE:?")
        try:
            interpolate(value, {"AGENTIC_OS_PROFILE": ""})
        except ValueError as e:
            assert "production, development or test" in str(e)
        else:
            raise AssertionError(f"suite-{suite}: an empty profile must not render")
        assert interpolate(value, {"AGENTIC_OS_PROFILE": launcher_default_profile()}) == launcher_default_profile()


def test_the_launcher_fills_every_key_the_compose_file_refuses_to_render_without():
    """Every `${KEY:?...}` in compose.yml is in the launcher's APPS_REQUIRED_ENV, and the reverse."""
    required = set(re.findall(r"\$\{(\w+):\?", COMPOSE_TEXT))
    assert required == launcher_required_keys(), (
        f"missing from APPS_REQUIRED_ENV: {sorted(required - launcher_required_keys())}; "
        f"not required by compose.yml: {sorted(launcher_required_keys() - required)}"
    )
    assert [line for line in ENV_EXAMPLE.splitlines() if line.startswith("AGENTIC_OS_PROFILE=")] == ["AGENTIC_OS_PROFILE="]
    for line in ENV_EXAMPLE.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in required:
            assert value == "", f".env.example must leave {key} empty (generated per installation, never a shared default)"
    assert "if let Some(updated) = env_with_required(&current, &mut random_hex)" in LAUNCHER


def test_the_bootstrap_generates_every_key_the_compose_file_requires():
    """suite.sh generates the keys through bundle-passwords.sh (Windows: .ps1); one missing there stops `up` at render time."""
    generated = set(re.findall(r"(?m)^password (\w+)", (APPS_DIR / "bundle-passwords.sh").read_text(encoding="utf-8")))
    ps1 = set(re.findall(r"(?m)^Set-Password '(\w+)'", (APPS_DIR / "bundle-passwords.ps1").read_text(encoding="utf-8")))
    required = set(re.findall(r"\$\{(\w+):\?", COMPOSE_TEXT)) - {"AGENTIC_OS_PROFILE"}
    assert required <= generated, sorted(required - generated)
    assert generated == ps1, sorted(generated ^ ps1)


def test_the_launcher_lists_the_suites_and_their_services():
    for suite in SUITE_NAMES:
        assert f'profile: "{suite}"' in LAUNCHER
        assert f'"{suite}" => "suite-{suite}"' in LAUNCHER


def test_every_file_the_compose_mounts_is_staged_into_the_snap():
    """The snap runs compose.yml from its read-only $SNAP/apps, so an unstaged relative bind source or required env file fails the whole `up`."""
    snapcraft = (ROOT / "snap" / "snapcraft.yaml").read_text(encoding="utf-8")
    sources = set()
    for svc in SERVICES.values():
        for m in svc.get("volumes") or []:
            if isinstance(m, str) and m.startswith("./"):
                sources.add(m.split(":", 1)[0][2:])
        for e in svc.get("env_file") or []:
            path = e["path"] if isinstance(e, dict) else e
            if path.startswith("./") and (not isinstance(e, dict) or e.get("required", True)):
                sources.add(path[2:])
    assert {"dashboards.yaml", "model.defaults.env"} <= sources
    for name in sorted(sources):
        assert f'"$CRAFT_PART_SRC/deploy/apps/{name}" "$CRAFT_PART_INSTALL/apps/{name}"' in snapcraft, f"{name} is not staged into $SNAP/apps"


def test_every_suite_reads_the_model_from_the_installations_model_env():
    """The desktop app writes <installation folder>/model.env (the person's model) and rewrites it on every change; every suite reads it
    after the defaults, and no `environment:` entry overrides it (environment wins over env_file in compose)."""
    assert "SUITE_ENV_DIR=" in ENV_EXAMPLE and 'store SUITE_ENV_DIR "$state"' in (APPS_DIR / "suite.sh").read_text(encoding="utf-8")
    defaults = (APPS_DIR / "model.defaults.env").read_text(encoding="utf-8")
    for name in ("REDEVOPS_LLM_BASE_URL", "REDEVOPS_LLM_MODEL", "REDEVOPS_LLM_API_KEY", "REDEVOPS_LLM_ALLOW_EXTERNAL",
                 "REDEVOPS_LLM_MAX_CLASSIFICATION"):
        assert re.search(rf"(?m)^{name}=", defaults)
    names = re.findall(r"(?m)^([A-Z][A-Z0-9_]*)=", defaults)
    assert all(n.startswith("REDEVOPS_LLM_") for n in names), f"canonical model names only, no alias: {names}"
    assert not re.search(r"(?m)^REDEVOPS_LLM_API_KEY=\S", defaults), "no key in the defaults"
    for suite in SUITE_NAMES:
        svc = SERVICES[f"suite-{suite}"]
        files = svc.get("env_file") or []
        assert files[0] == {"path": "./model.defaults.env"}
        assert files[1] == {"path": "${SUITE_ENV_DIR:-./.suite/rails-suite}/model.env", "required": False}
        llm = [k for k in svc["environment"] if k.startswith(("REDEVOPS_LLM_", "OPENAI_", "SIDEKICK_MODEL_", "RDO_LLM_", "CHAT_LLM_"))]
        assert not llm, f"suite-{suite}: {llm} in environment would override model.env"
