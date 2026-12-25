"""Static guards for the Snap Store draft (snap/snapcraft.yaml, docs/release/SNAP_STORE.md). No snapcraft, no VM.

The snap's permission set is a security decision: a change to it is an owner decision (docs/release/SNAP_STORE.md section 2), so
these tests pin it and fail on any widening until the test and the document are changed together on purpose."""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SNAP = yaml.safe_load((ROOT / "snap" / "snapcraft.yaml").read_text(encoding="utf-8"))
WRAPPER = (ROOT / "snap" / "local" / "agentic-apps-snap").read_text(encoding="utf-8")
BUILDER = (ROOT / "snap" / "local" / "build-payload.sh").read_text(encoding="utf-8")


def test_confinement_is_strict_and_the_grade_is_stable():
    assert SNAP["confinement"] == "strict"
    # owner decision 2026-12-06 ("Switch to stable", docs/release/SNAP_STORE.md section 7): the grade lets the Store
    # accept a revision on candidate/stable; promoting one there stays the owner's own `snapcraft release`
    assert SNAP["grade"] == "stable", "the grade is the owner's decision of 2026-12-06; change it only with the owner"
    assert SNAP["base"] == "core24"


def test_the_only_declared_interfaces_are_network_network_bind_and_docker():
    apps = SNAP["apps"]
    assert len(apps) == 1
    (app,) = apps.values()
    # docker added 2026-11-20, owner decision O-SNAP-2 (docs/release/SNAP_STORE.md) - super-privileged, not
    # auto-connected, needs a Store manual-review grant before `snap connect railsapps:docker` can succeed.
    assert sorted(app["plugs"]) == ["docker", "network", "network-bind"], app["plugs"]
    assert app["extensions"] == ["gnome"], "the gnome extension adds desktop/wayland/x11/opengl/gsettings and nothing privileged"
    assert "plugs" not in SNAP or not SNAP["plugs"], "no top-level plug declarations"
    assert "slots" not in SNAP and "hooks" not in SNAP


def test_no_other_privileged_interface_or_classic_anywhere_in_the_snap_sources():
    """docker is the one deliberate exception (test above); every other privileged interface or classic
    confinement must still never appear anywhere in this file, by accident or otherwise."""
    text = (ROOT / "snap" / "snapcraft.yaml").read_text(encoding="utf-8")
    for forbidden in ("classic", "home:", "removable-media", "system-files", "ssh-keys", "process-control",
                      "password-manager-service", "personal-files", "devmode", "login-session-control"):
        # the header comment names what is NOT requested; only non-comment lines count
        live = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
        assert not any(forbidden in ln for ln in live), forbidden


def test_the_wrapper_and_builder_do_not_escalate():
    for name, body in (("wrapper", WRAPPER), ("builder", BUILDER)):
        for forbidden in ("sudo", "docker", "chmod 777", "setcap", "pkexec"):
            assert forbidden not in body, f"{name} mentions {forbidden}"
    assert "umask 077" in WRAPPER and "SNAP_USER_COMMON" in WRAPPER
    assert "WEBKIT_DISABLE_SANDBOX" not in WRAPPER + BUILDER + (ROOT / "snap" / "snapcraft.yaml").read_text(encoding="utf-8"), (
        "disabling the WebKit sandbox is an owner decision (SNAP_STORE.md), not applied")


def test_the_snap_builds_both_architectures_and_is_named_for_the_owners_registered_store_name():
    assert set(SNAP["platforms"]) == {"amd64", "arm64"}
    assert "license" not in SNAP, "the family licence has no SPDX id; the listing licence field is an owner decision"
    # registered by the owner on the Snap Store (2026-11-19); the app key under `apps:` matches so the
    # installed command is plain `railsapps`, not `railsapps.<something>`
    assert SNAP["name"] == "railsapps"
    assert set(SNAP["apps"]) == {"railsapps"}


def _staged() -> dict[str, str]:
    staged = {}
    for entry in SNAP["parts"]["app"]["stage-packages"]:
        name, _, version = entry.partition("=")
        staged[name] = version
    return staged


def test_the_bundled_docker_client_speaks_an_api_current_ubuntu_daemons_accept():
    """Ubuntu 24.04's docker.io 29.x daemon refuses clients below API 1.44 (Docker 25.0). The first pins (docker.io 24.0.7 =
    API 1.43, docker-compose-v2 2.24.6) made the Apps screen fail against it even with the docker interface connected.
    Both stay exact pins (a build is reproducible and the snap's source inventory names one version)."""
    staged = _staged()
    docker, compose = staged["docker.io"], staged["docker-compose-v2"]
    assert docker and compose, "docker.io and docker-compose-v2 stay pinned to exact archive versions"
    assert int(docker.split(":")[-1].split(".")[0]) >= 25, f"docker.io {docker} speaks API < 1.44"
    major, minor = (int(x) for x in compose.split(":")[-1].split(".")[:2])
    assert (major, minor) >= (2, 40), f"docker-compose-v2 {compose} is older than the one qualified against docker.io 29 (2.40)"


def test_the_staged_packages_are_recorded_in_the_snap_and_the_docker_notice_is_kept():
    build = SNAP["parts"]["app"]["override-build"]
    recorder = (ROOT / "snap" / "local" / "record-staged-packages.sh").read_text(encoding="utf-8")
    assert 'snap/local/record-staged-packages.sh" "$CRAFT_PART_SRC/../stage_packages" "$CRAFT_PART_INSTALL"' in build
    assert "usr/share/doc/railsapps/staged-packages.tsv" in recorder and "dpkg-deb -f" in recorder
    assert '-ge 25' in recorder, "the build refuses a Docker client below API 1.44"
    # Apache-2.0 section 4: the copyright and NOTICE files of docker.io travel with the binaries
    assert not any(p.startswith("-usr/share/doc/") for p in SNAP["parts"]["app"]["prime"])
    for forbidden in ("sudo", "chmod 777", "setcap", "pkexec", "curl", "wget"):
        assert forbidden not in recorder, forbidden
