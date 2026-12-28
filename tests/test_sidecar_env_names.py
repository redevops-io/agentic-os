"""The desktop sidecar receives every environment variable the runtime reads, and only those.

deploy/launcher/src-tauri/src/runtime_env_names.txt is generated from the source by
scripts/generate_sidecar_env_names.py and compiled into the launcher (sidecar_env.rs). This test fails when the code
reads a variable the checked-in list lacks (regenerate and commit), and pins the names the review found missing."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIST = ROOT / "deploy" / "launcher" / "src-tauri" / "src" / "runtime_env_names.txt"


def _names():
    return {line.strip() for line in LIST.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#")}


def test_the_checked_in_list_is_what_the_generator_produces():
    out = subprocess.run([sys.executable, str(ROOT / "scripts" / "generate_sidecar_env_names.py"), "--check"],
                         capture_output=True, text=True, timeout=120, cwd=ROOT)
    assert out.returncode == 0, out.stderr + "\nregenerate: python3 scripts/generate_sidecar_env_names.py"


def test_the_names_the_runtime_needs_are_listed():
    names = _names()
    for n in ("GROQ_API_KEY", "CEREBRAS_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY", "XAI_API_KEY", "OPENAI_API_KEY",
              "RDO_LLM_API_KEY", "MISSION_PLANNER_API_KEY", "SIDEKICK_MODEL_API_KEY",
              "AGENTIC_OS_SLACK_BOT_TOKEN", "AGENTIC_OS_DISCORD_BOT_TOKEN", "AGENTIC_OS_TELEGRAM_TOKEN",
              "AGENTIC_OS_TWILIO_AUTH_TOKEN", "REDEVOPS_BOT_TOKEN", "WHATSAPP_ACCESS_TOKEN", "AGENT_GATEWAY_TOKEN",
              "MISSION_PLANE_TOKEN", "PERMISSIONS_KEY", "PERMISSIONS_ADMIN_KEY", "AGENTIC_OS_API_KEY",
              "AGENTIC_OS_SERVICE_TOKENS", "HUBSPOT_API_KEY", "APOLLO_API_KEY", "ERPNEXT_URL", "ERPNEXT_API_KEY",
              "TWENTY_BASE_URL", "TWENTY_API_KEY", "CHATWOOT_API_TOKEN", "LAGO_API_KEY", "UMAMI_URL", "POSTIZ_API_KEY",
              "METABASE_SESSION", "VAULT_ADDR", "VAULT_TOKEN", "VAULT_MOUNT", "KEEPASSXC_CLI", "REDEVOPS_SECRET_MASTER_KEY",
              "REDEVOPS_KEEPASSXC_PASSWORD_ENV", "REDEVOPS_SECRETS_FILE", "AGENTIC_OS_APPROVAL_SECRET"):
        assert n in names, n


def test_no_unrelated_credential_or_injection_variable_is_listed():
    names = _names()
    for n in ("AWS_SECRET_ACCESS_KEY", "AWS_ACCESS_KEY_ID", "GITHUB_TOKEN", "GH_TOKEN", "STRIPE_SECRET_KEY", "NPM_TOKEN",
              "ANTHROPIC_API_KEY", "CLOUDFLARE_API_TOKEN", "SSH_AUTH_SOCK", "KUBECONFIG", "DOCKER_CONFIG",
              "LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "PYTHONPATH", "NODE_OPTIONS", "BASH_ENV"):
        assert n not in names, n


def test_the_dev_wildcard_opt_in_is_never_forwarded_to_the_packaged_sidecar():
    """The list is an allowlist: what it names, the launcher forwards. The development wildcard opt-in is read by the runtime
    but must never reach a packaged sidecar, so it is left out of the list and refused by name in sidecar_env.rs (also when
    AGENTIC_OS_SIDECAR_ENV or a child-env/credentials setting names it). The Rust side is tested by cargo test there."""
    name = "AGENTIC_OS_DEV_WILDCARD_GRANTS"
    assert name not in _names()
    rs = (ROOT / "deploy" / "launcher" / "src-tauri" / "src" / "sidecar_env.rs").read_text(encoding="utf-8")
    assert f'pub const NEVER_FORWARDED: &[&str] = &["{name}"];' in rs
    assert "never_forwarded(n)" in rs and "never_forwarded(&name)" in rs      # both the name collection and the copy check it
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import generate_sidecar_env_names as gen   # noqa: PLC0415
    finally:
        sys.path.pop(0)
    assert name in gen.NEVER_FORWARDED and name not in gen.generate()


def test_the_agent_port_setting_reaches_the_sidecar_in_the_store_build_only():
    """Review F6 of #1154: AGENTIC_OS_AGENT_PORTS opens the stable agent port. Only the Store launcher (feature `mas`) passes it
    (STORE_ONLY in sidecar_env.rs, by any route that adds names); the generated list leaves it out, so other builds never do."""
    name = "AGENTIC_OS_AGENT_PORTS"
    assert name not in _names()
    rs = (ROOT / "deploy" / "launcher" / "src-tauri" / "src" / "sidecar_env.rs").read_text(encoding="utf-8")
    assert f'"{name}"' in _store_only_rs(rs)
    assert '(!cfg!(feature = "mas") && store_only(name))' in rs and 'if cfg!(feature = "mas") { STORE_ONLY }' in rs
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import generate_sidecar_env_names as gen   # noqa: PLC0415
    finally:
        sys.path.pop(0)
    assert name in gen.STORE_ONLY and name not in gen.generate()


def _store_only_rs(rs: str) -> str:
    """The list of the STORE_ONLY constant in sidecar_env.rs."""
    start = rs.index("pub const STORE_ONLY: &[&str] = &[")
    return rs[start:rs.index("];", start)]


def test_the_distribution_marker_reaches_the_sidecar_in_the_store_build_only():
    """AGENTIC_OS_DISTRIBUTION=mas makes the sidecar the Store distribution (no built-in endpoints, the Store's Sidekick answers). The
    Store sidecar sets it itself (its PyInstaller runtime hook, unconditionally); no other build may receive it from the session, so it
    is STORE_ONLY in the launcher and the generator, and the generated list leaves it out."""
    name = "AGENTIC_OS_DISTRIBUTION"
    assert name not in _names()
    rs = (ROOT / "deploy" / "launcher" / "src-tauri" / "src" / "sidecar_env.rs").read_text(encoding="utf-8")
    assert f'"{name}"' in _store_only_rs(rs) and '"AGENTIC_OS_AGENT_PORTS"' in _store_only_rs(rs)
    assert "fn the_distribution_marker_passes_in_the_store_build_only()" in rs
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import generate_sidecar_env_names as gen   # noqa: PLC0415
    finally:
        sys.path.pop(0)
    assert name in gen.STORE_ONLY and name not in gen.generate()
    hook = (ROOT / "packaging" / "pyi_rth_mas_distribution.py").read_text(encoding="utf-8")
    assert 'os.environ["AGENTIC_OS_DISTRIBUTION"] = "mas"' in hook
