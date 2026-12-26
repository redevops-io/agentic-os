"""Static guards for the Snap Store draft (snap/snapcraft.yaml, docs/release/SNAP_STORE.md). No snapcraft, no VM.

The snap's permission set is a security decision: a change to it is an owner decision (docs/release/SNAP_STORE.md section 2), so
these tests pin it and fail on any widening until the test and the document are changed together on purpose."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SNAP = yaml.safe_load((ROOT / "snap" / "snapcraft.yaml").read_text(encoding="utf-8"))
WRAPPER = (ROOT / "snap" / "local" / "agentic-apps-snap").read_text(encoding="utf-8")
BUILDER = (ROOT / "snap" / "local" / "build-payload.sh").read_text(encoding="utf-8")


def test_confinement_is_strict_and_the_grade_is_stable():
    assert SNAP["confinement"] == "strict"
    # owner decision 2026-12-06 ("Switch to stable", docs/release/SNAP_STORE.md section 7): the grade lets the Store
    # accept a revision on candidate/stable; CI uploads to candidate, promoting one to stable stays the owner's own `snapcraft release`
    assert SNAP["grade"] == "stable", "the grade is the owner's decision of 2026-12-06; change it only with the owner"
    assert SNAP["base"] == "core24"


def test_the_only_declared_interfaces_are_network_network_bind_docker_and_removable_media():
    apps = SNAP["apps"]
    assert len(apps) == 1
    (app,) = apps.values()
    # docker added 2026-11-20, owner decision O-SNAP-2 (docs/release/SNAP_STORE.md) - super-privileged, not
    # auto-connected, needs a Store manual-review grant before `snap connect railsapps:docker` can succeed.
    # removable-media added 2026-12-23, owner decision for release finding SNAP-B2 (docs/release/SNAP_STORE.md): optional, not
    # auto-connected (snapd's default for it, and no auto-connection is requested from the Store); the user connects it.
    # home is NOT added: the folders the user chooses come through the XDG Desktop Portals (persistent document-portal grants).
    assert sorted(app["plugs"]) == ["docker", "network", "network-bind", "removable-media"], app["plugs"]
    assert app["extensions"] == ["gnome"], "the gnome extension adds desktop/wayland/x11/opengl/gsettings and nothing privileged"
    assert "plugs" not in SNAP or not SNAP["plugs"], "no top-level plug declarations"
    assert "slots" not in SNAP and "hooks" not in SNAP


def test_no_other_privileged_interface_or_classic_anywhere_in_the_snap_sources():
    """docker and removable-media are the deliberate exceptions (test above); every other privileged interface or classic
    confinement must still never appear anywhere in this file, by accident or otherwise. ``home`` stays out: the portals cover it."""
    text = (ROOT / "snap" / "snapcraft.yaml").read_text(encoding="utf-8")
    for forbidden in ("classic", "home:", "system-files", "ssh-keys", "process-control",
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


def test_the_bundled_docker_client_speaks_an_api_current_ubuntu_daemons_accept():
    """Ubuntu's docker.io 29.x daemon refuses clients below API 1.44 (Docker 25.0). The first pins (docker.io 24.0.7 =
    API 1.43, docker-compose-v2 2.24.6, from the never-changing release pocket) made the bundled `docker` command (the
    `docker login` the Apps screen tells the user to run) fail against it. An exact pin from noble-updates stops building
    at Ubuntu's next update, so the packages are unpinned and the build refuses anything below the floors (and records
    what it staged)."""
    staged = SNAP["parts"]["app"]["stage-packages"]
    assert "docker.io" in staged and "docker-compose-v2" in staged, "unpinned: the newest noble-updates build"
    assert not [p for p in staged if str(p).startswith(("docker.io=", "docker-compose-v2="))]
    recorder = (ROOT / "snap" / "local" / "record-staged-packages.sh").read_text(encoding="utf-8")
    assert 'at_least docker.io 25 0 ' in recorder, "the build refuses a Docker client below API 1.44"
    assert 'at_least docker-compose-v2 2 40 ' in recorder, "the Apps screen runs the compose plugin itself: it has a floor too"


def test_the_staged_packages_are_recorded_in_the_snap_and_the_docker_notice_is_kept():
    build = SNAP["parts"]["app"]["override-build"]
    recorder = (ROOT / "snap" / "local" / "record-staged-packages.sh").read_text(encoding="utf-8")
    assert 'snap/local/record-staged-packages.sh" "$CRAFT_PART_SRC/../stage_packages" "$CRAFT_PART_INSTALL"' in build
    # no libjbig (owner ruling 2026-12-25): the TIFF loader chain is taken out of the install directory before the record is written, and the
    # record is told which staged packages went whole
    prune = build.index('packaging/sbom/bundle_prune.py" snap --root "$CRAFT_PART_INSTALL"')
    assert prune < build.index("record-staged-packages.sh") and build.index("build-payload.sh") < prune
    assert build.count('"$CRAFT_PART_BUILD/removed-packages.txt"') == 3
    # every staged package's notice is copied where the gnome extension's gpu-2404 cleanup does not delete it, after the prune, and a
    # missing copy (exit 3) is left to the inventory, which refuses it if the package ships files
    notices = build.index('packaging/sbom/package_notices.py" snap --root "$CRAFT_PART_INSTALL"')
    assert prune < notices and '--notice-debs "$CRAFT_PART_SRC/../notice_debs"' in build and "|| [ $? -eq 3 ]" in build
    assert "zstd" in SNAP["parts"]["app"]["build-packages"]
    # the record is rewritten at prime to what ships after the gnome extension's gpu-2404 cleanup (which runs after every part), by running
    # that part's own script on a copy of the prime directory; the inventory then checks the record both ways
    prime = SNAP["parts"]["app"]["override-prime"]
    assert prime.index("craftctl default") < prime.index('packaging/sbom/prime_record.py" snap --prime "$CRAFT_PRIME"')
    assert '--cleanup "$CRAFT_PART_SRC/../../gnome/gpu/cleanup/src/bin/gpu-2404-cleanup" --provider mesa-2404' in prime
    assert SNAP["base"] == "core24" and SNAP["apps"]["railsapps"]["extensions"] == ["gnome"], "the cleanup script and provider are core24's"
    assert "|| " not in prime and "set -eux" in prime, "a refusal stops the build"
    assert "usr/share/doc/railsapps" in recorder and "staged-packages.tsv" in recorder and "dpkg-deb -f" in recorder
    # Apache-2.0 section 4: the copyright and NOTICE files of docker.io travel with the binaries, and the licence text
    # their copyright file points to is copied into the snap
    assert not any(p.startswith("-usr/share/doc/") for p in SNAP["parts"]["app"]["prime"])
    assert "/usr/share/common-licenses/Apache-2.0" in recorder
    for forbidden in ("sudo", "chmod 777", "setcap", "pkexec", "curl", "wget"):
        assert forbidden not in recorder, forbidden


def _fake_deb(where: Path, package: str, version: str, source: str = "") -> None:
    root = where / f"{package}-{version}"
    (root / "DEBIAN").mkdir(parents=True)
    fields = [f"Package: {package}", f"Version: {version}", "Architecture: all", "Maintainer: test <test@invalid>",
              "Description: test"] + ([f"Source: {source}"] if source else [])
    (root / "DEBIAN" / "control").write_text("\n".join(fields) + "\n", encoding="utf-8")
    subprocess.run(["dpkg-deb", "-b", "--root-owner-group", str(root), str(where / f"{package}.deb")],
                   check=True, capture_output=True)


@pytest.mark.skipif(not shutil.which("dpkg-deb") or not Path("/usr/share/common-licenses/Apache-2.0").exists(),
                    reason="needs dpkg-deb and base-files (Debian/Ubuntu)")
@pytest.mark.parametrize("docker, compose, ok", [
    ("29.1.3-0ubuntu3~24.04.2", "2.40.3+ds1-0ubuntu1~24.04.1", True),
    ("24.0.7-0ubuntu4", "2.40.3+ds1-0ubuntu1~24.04.1", False),
    ("29.1.3-0ubuntu3~24.04.2", "2.24.6+ds1-0ubuntu2", False),
])
def test_the_recorder_writes_the_table_and_enforces_the_floors(tmp_path, docker, compose, ok):
    debs, install = tmp_path / "debs", tmp_path / "install"
    debs.mkdir()
    _fake_deb(debs, "docker.io", docker, "docker.io-app")
    _fake_deb(debs, "docker-compose-v2", compose)
    _fake_deb(debs, "libfoo1", "1.2-3build1", "foo (1.2-3)")
    run = subprocess.run(["sh", str(ROOT / "snap" / "local" / "record-staged-packages.sh"), str(debs), str(install)],
                         capture_output=True, text=True)
    assert (run.returncode == 0) is ok, run.stderr
    rows = (install / "usr/share/doc/railsapps/staged-packages.tsv").read_text(encoding="utf-8").splitlines()
    assert rows[0] == "package\tversion\tarchitecture\tsource\tsource_version"
    assert f"docker.io\t{docker}\tall\tdocker.io-app\t{docker}" in rows
    assert "libfoo1\t1.2-3build1\tall\tfoo\t1.2-3" in rows
    assert f"docker-compose-v2\t{compose}\tall\tdocker-compose-v2\t{compose}" in rows


@pytest.mark.skipif(not shutil.which("dpkg-deb") or not Path("/usr/share/common-licenses/Apache-2.0").exists(),
                    reason="needs dpkg-deb and base-files (Debian/Ubuntu)")
def test_the_recorder_leaves_out_what_bundle_prune_removed_whole(tmp_path):
    debs, install = tmp_path / "debs", tmp_path / "install"
    debs.mkdir()
    _fake_deb(debs, "docker.io", "29.1.3-0ubuntu3~24.04.2", "docker.io-app")
    _fake_deb(debs, "docker-compose-v2", "2.40.3+ds1-0ubuntu1~24.04.1")
    _fake_deb(debs, "libjbig0", "2.1-6.1ubuntu2", "jbigkit")
    _fake_deb(debs, "libfoo1", "1.2-3build1", "foo (1.2-3)")
    removed = tmp_path / "removed-packages.txt"
    removed.write_text("libjbig0\n", encoding="utf-8")
    recorder = str(ROOT / "snap" / "local" / "record-staged-packages.sh")
    run = subprocess.run(["sh", recorder, str(debs), str(install), str(removed)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    rows = (install / "usr/share/doc/railsapps/staged-packages.tsv").read_text(encoding="utf-8").splitlines()
    assert not [r for r in rows if r.startswith("libjbig0\t")] and "libfoo1\t1.2-3build1\tall\tfoo\t1.2-3" in rows
    assert subprocess.run(["sh", recorder, str(debs), str(install), str(tmp_path / "missing.txt")], capture_output=True).returncode != 0
