"""The agent MCP helper rails-mcp ships in every desktop build, so every list that names what a signed release holds names it too.

Pinned here (text checks; the behaviour is exercised by tests/test_signing_procedure_r0prime.py, tests/test_windows_prebuild.py,
tests/test_windows_signing_review_fixes.py, tests/test_nsis_state_diff.py and tests/test_packaging_sbom.py):
  * macOS (sign_and_notarize_r0prime_macos_v3.sh): Contents/MacOS holds exactly the launcher, the sidecar and rails-mcp; rails-mcp is signed with
    its own identifier, the hardened runtime and NO entitlements, verified like the others, hashed in SIGNED-BINARIES.sha256 and compared after
    the copy out of the output dmg.
  * Windows: the hand-off helper gives rails-mcp.exe the role 'helper', the signing script accepts that role in the inner stage only, the
    prebuild manifest knows it, the NSIS footprint names it as a signed payload, and the workflows carry it in the build state they compare.
  * The acceptance checks of an installed or mounted build expect it.
No signing is run here.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SIGN = ROOT / "packaging" / "signing"
sys.path.insert(0, str(SIGN))
sys.path.insert(0, str(ROOT / "packaging" / "tools"))

import identity as ident  # noqa: E402
import windows_prebuild_manifest as wpm  # noqa: E402

R0 = ident.resolve()
MAC = (SIGN / "sign_and_notarize_r0prime_macos_v3.sh").read_text(encoding="utf-8")
WIN = (SIGN / "sign_windows_r0prime_v3.sh").read_text(encoding="utf-8")
HANDOFF = (SIGN / "r0prime_win_signcommand.sh").read_text(encoding="utf-8")
WORKFLOWS = ROOT / ".github" / "workflows"


def test_identity_names_the_helper_for_the_signing_scripts():
    assert R0["helper_binary_name"] == "rails-mcp" and R0["helper_signing_identifier"] == "io.redevops.agentic-apps.r0prime.rails-mcp"
    assert 'HELPER_EXE="$(idj r0prime.helper_binary_name)"; HELPER_ID="$(idj r0prime.helper_signing_identifier)"' in MAC
    assert 'HELPER_NAME="$(idj r0prime.helper_binary_name)"' in WIN


def test_macos_contents_macos_is_exactly_three_files_and_nothing_else():
    assert '[ "$NMACOS" = 3 ] || fail' in MAC and '[ "$NMACOS" = 2 ]' not in MAC
    assert 'for b in "$MAIN_EXE" "$SIDECAR_EXE" "$HELPER_EXE"; do' in MAC          # present (regular files) and arm64-only
    assert '! -path "$MACOS/$MAIN_EXE" ! -path "$MACOS/$SIDECAR_EXE" ! -path "$MACOS/$HELPER_EXE" | head -5' in MAC     # any other executable fails
    assert 'case "$f" in "$MACOS/$MAIN_EXE"|"$MACOS/$SIDECAR_EXE"|"$MACOS/$HELPER_EXE") continue;; esac' in MAC          # any other Mach-O fails


def test_macos_helper_is_signed_inside_out_with_its_identifier_runtime_and_no_entitlements():
    signs = [l.strip() for l in MAC.splitlines() if re.match(r"^cs ", l)]
    assert [s.split("#")[0].strip() for s in signs] == [
        'cs --identifier "$SIDECAR_ID" --entitlements "$ENTITLEMENTS" "$MACOS/$SIDECAR_EXE"',
        'cs --identifier "$HELPER_ID" "$MACOS/$HELPER_EXE"',
        'cs "$MACOS/$MAIN_EXE"',
        'cs "$APP"',
    ]
    assert 'cs() { csign --options runtime "$@"; }' in MAC                            # hardened runtime on every one
    assert 'check_bin "$MACOS/$HELPER_EXE" helper 0 "$HELPER_ID"' in MAC             # verified: runtime, identifier, entitlements exactly {}


def test_macos_helper_is_hashed_and_compared_after_the_copy_out():
    assert 'echo "$(sha "$MACOS/$HELPER_EXE")  Contents/MacOS/$HELPER_EXE"' in MAC
    assert 'fail "the agent helper in the output dmg differs from the signed helper"' in MAC
    assert "does not hold exactly the launcher, the sidecar and the agent helper" in MAC
    assert "for l in sidecar helper launcher bundle; do evblock" in MAC


def test_windows_helper_role_in_the_handoff_the_signing_script_and_the_manifest():
    assert "  rails-mcp.exe|rails-mcp-*.exe) ROLE=helper;;" in HANDOFF
    assert '^(launcher|sidecar|helper|uninstaller)-([0-9a-f]{64})\\.exe$' in WIN
    assert "inner:launcher|inner:sidecar|inner:helper|inner:uninstaller|container:msi|container:nsis) ;;" in WIN
    assert wpm.role_of("helper-" + "a" * 64 + ".exe") == "helper" and wpm.role_of("rails-mcp.exe") == "helper"
    assert wpm.role_of("sidecar-" + "a" * 64 + ".exe") == "sidecar" and wpm.role_of("launcher-" + "a" * 64 + ".exe") == "launcher"


def test_windows_nsis_footprint_names_the_helper_as_a_signed_payload():
    declared = json.loads((SIGN / "nsis-declared-footprint.json").read_text(encoding="utf-8"))
    assert sorted(declared["signed_payload_names"]) == sorted(["agentic-r0prime.exe", "rails-mcp.exe", "redevops-sidecar.exe", "uninstall.exe"])
    assert R0["helper_exe_windows"] in declared["signed_payload_names"]


def test_windows_workflows_carry_the_helper_in_every_build_state_they_compare():
    for name in ("windows-prebuild-r0prime.yml", "windows-prebuild-r0prime-arm64.yml", "windows-signing-r0prime.yml", "windows-signing-r0prime-arm64.yml"):
        text = (WORKFLOWS / name).read_text(encoding="utf-8")
        sidecar = text.count("deploy/launcher/src-tauri/target/release/redevops-sidecar.exe")
        assert sidecar >= 1 and text.count("deploy/launcher/src-tauri/target/release/rails-mcp.exe") == sidecar, name
    x64 = (WORKFLOWS / "windows-signing-r0prime.yml").read_text(encoding="utf-8")
    assert "the agent helper rails-mcp.exe is not installed next to the uninstaller" in x64 and "the agent helper rails-mcp.exe is still on disk after the uninstall" in x64
    arm = (WORKFLOWS / "windows-signing-r0prime-arm64.yml").read_text(encoding="utf-8")
    assert "the agent helper rails-mcp.exe is not installed next to the sidecar" in arm and "the agent helper is still on disk after the $kind uninstall" in arm


def test_acceptance_checks_expect_the_helper():
    dmg = (ROOT / "packaging" / "acceptance" / "macos-r0prime" / "verify_dmg.sh").read_text(encoding="utf-8")
    assert 'HELPER_REL="Contents/MacOS/rails-mcp"' in dmg and '"$SIDECAR_REL"|"$HELPER_REL"|"Contents/MacOS/$BEXE") ;;' in dmg
    ps = (ROOT / "packaging" / "acceptance" / "windows-r0prime" / "02-Verify-Installed.ps1").read_text(encoding="utf-8")
    assert "@($script:LauncherExe, 'redevops-sidecar.exe', 'rails-mcp.exe', 'uninstall.exe')" in ps
    listing = (ROOT / "tests" / "fixtures" / "licences" / "r0prime-macos-app.listing").read_text(encoding="utf-8").splitlines()
    assert "Contents/MacOS/rails-mcp" in listing


def test_review_f8_the_staged_helper_is_the_built_one_and_its_hash_is_in_the_build_manifest():
    text = (ROOT / "packaging" / "build-launcher.sh").read_text(encoding="utf-8")
    assert 'cmp -s "$HELPER_BUILT" "$HELPER_STAGED"' in text and "is missing or is not the one deploy/mcp-helper built" in text
    assert '${HELPER_STAGED:+--artifact "rails_mcp=$HELPER_STAGED"}' in text
    assert 'if [ "${SIDECAR_LAYOUT:-onefile}" != onedir ]; then' in text          # the Store flavour installs its own sandboxed copy


def test_review_f7_ci_runs_the_installed_layout_with_the_helper_beside_the_frozen_sidecar():
    wf = (WORKFLOWS / "native-packaging.yml").read_text(encoding="utf-8")
    assert 'cp "${staged[0]}" "$beside"' in wf and "RDO_EXPECT_HELPER=1 cargo test --locked agents_commands -- --ignored" in wf
    rs = (ROOT / "deploy" / "launcher" / "src-tauri" / "src" / "main.rs").read_text(encoding="utf-8")
    assert 'std::env::var("RDO_EXPECT_HELPER").as_deref() != Ok("1")' in rs and '"RAILS_TOKEN_FILE": v["token_file"]' in rs
