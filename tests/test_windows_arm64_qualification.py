"""Windows on Arm (arm64): qualified like the other installers (desktop-candidate-acceptance.yml, scripts/release/windows_arm64_retention.py) and published as
the GHCR OCI artifact (oci-desktop-release.yml, scripts/release/oci_desktop_artifact.py), owner decision 2026-12-28.

required_gates.json is bound byte for byte by the owner's signed pre-sign records: the arm64 jobs leave it, and the seven-variant retention job, exactly as
they were. Static and local: nothing is contacted, nothing is dispatched."""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from fnmatch import fnmatch
from pathlib import Path

import pytest
import yaml

from tests import test_gate_retention as tgr

ROOT = Path(__file__).resolve().parent.parent
ACCEPTANCE = ROOT / ".github" / "workflows" / "desktop-candidate-acceptance.yml"
OCI = ROOT / ".github" / "workflows" / "oci-desktop-release.yml"
LIST = ROOT / "packaging" / "acceptance" / "required_gates.json"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


WAR = _load("windows_arm64_retention", ROOT / "scripts" / "release" / "windows_arm64_retention.py")
ODA = _load("oci_desktop_artifact", ROOT / "scripts" / "release" / "oci_desktop_artifact.py")
gr = tgr.gr
MANIFEST = json.loads(LIST.read_text(encoding="utf-8"))
ARM = list(WAR.ARM64_OF.values())


def jobs(path=ACCEPTANCE):
    return yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]


def pinned():
    """(tag, kind, url, sha256) of each previous Windows arm64 installer the workflow pins."""
    env = jobs()["arm64-candidate"]["env"]["ARM64_PREVIOUS"]
    return [tuple(line.split()) for line in env.splitlines() if line.strip()]


SOURCES = sorted({p[0] for p in pinned()})


# ── the arm64 retention: every gate of windows-x64, on each arm64 variant ────────────────────────────────────────────────────────────

def arm64_evidence(root: Path, derived=None, source_run="999", skip=()):
    d_ = derived or WAR.derive(MANIFEST, SOURCES)
    ev = root / "evidence-arm64"
    for v in d_["variants"]:
        d = ev / tgr.slug(v)
        steps = {s["id"]: {"outcome": "skipped" if s["id"] in skip else "success"} for s in d_["candidate_steps"] if gr.applies(s, v, d_)}
        tgr.write(d / "variant.json", {"job": "candidate", "variant": v, "candidate_run_id": "1", "steps": steps, "installer_sha256": "a" * 64,
                                       "candidate_head_sha": "c" * 40, "installer_source": {"run": source_run, "artifact": "signed-containers-final"}})
        for g in d_["candidate_gates"]:
            if gr.applies(g, v, d_) and g["id"] not in skip:
                tgr.write(d / g["file"], tgr.passing_doc(g, v))
        for src in d_["upgrade_from"]:
            if src in skip:
                continue
            u = ev / tgr.slug(f"upgrade {v} {src}")
            tgr.write(u / "variant.json", {"job": "upgrade", "variant": v, "from": src, "installer_sha256": "a" * 64})
            for g in d_["upgrade_gates"]:
                tgr.write(u / g["file"], tgr.passing_doc(g, v))
    return ev


def test_the_derivation_reads_the_list_and_never_changes_it():
    before = LIST.read_bytes()
    original = copy.deepcopy(MANIFEST)
    d = WAR.derive(MANIFEST, SOURCES)
    assert MANIFEST == original and LIST.read_bytes() == before
    assert d["variants"] == ARM and d["all_variants"] == MANIFEST["variants"] + ARM
    assert d["upgrade_from"] == [s for s in MANIFEST["upgrade_from"] if s in SOURCES] and d["upgrade_from"]
    assert d["candidate_steps"][-1]["id"] == "arch-windows-arm64"
    for x64, arm in WAR.ARM64_OF.items():                             # every gate and step of windows-x64 applies to its arm64 twin
        for key in ("candidate_gates", "candidate_steps", "upgrade_gates"):
            for g_x, g_a in zip(MANIFEST[key], d[key]):
                if gr.applies(g_x, x64, MANIFEST):
                    assert gr.applies(g_a, arm, d), (key, g_x["id"], arm)
    assert len(WAR.x64_units(MANIFEST, d["upgrade_from"])) > 2 * len(MANIFEST["upgrade_gates"])


def test_the_derivation_refuses_upgrade_sources_the_list_does_not_name():
    # the class the derivation raises is the one of the gate_retention module IT loaded: in a full run another test may have put a different
    # module object under that name (CI run 52288489517: the refusal was raised and not recognised as gr.Misconfigured)
    refused = WAR.gate_retention().Misconfigured
    with pytest.raises(refused, match="upgrade sources"):
        WAR.derive(MANIFEST, ["r0prime-v9.9.9"])
    broken = copy.deepcopy(MANIFEST)
    broken["variants"] = [v for v in broken["variants"] if not v.startswith("windows-x64")]
    with pytest.raises(refused, match="nothing to carry over"):
        WAR.derive(broken, SOURCES)


def test_complete_arm64_evidence_qualifies(tmp_path):
    report = WAR.judge(MANIFEST, arm64_evidence(tmp_path), SOURCES, "999")
    assert report["verdict"] == "QUALIFIED", report["blocking"][:5]
    assert {v for (_, v) in {(s["gate"], s["variant"]) for s in report["satisfied_gates"]}} >= set(ARM)


@pytest.mark.parametrize("skip", ["arch-windows-arm64", "native-check", "launcher-window-windows", "r0prime-v0.1.12"])
def test_a_gate_step_or_upgrade_source_missing_on_arm64_is_not_qualified(tmp_path, skip):
    ids = {g["id"] for g in MANIFEST["candidate_gates"]}
    assert skip in ids or skip in SOURCES or skip == "arch-windows-arm64"
    report = WAR.judge(MANIFEST, arm64_evidence(tmp_path, skip=(skip,)), SOURCES, "999")
    assert report["verdict"] == "NOT QUALIFIED" and report["blocking"]


def test_installers_of_another_run_or_x64_evidence_are_not_qualified(tmp_path):
    ev = arm64_evidence(tmp_path)
    report = WAR.judge(MANIFEST, ev, SOURCES, "1000")
    assert report["verdict"] == "NOT QUALIFIED" and any(f["gate"] == "installer source" for f in report["blocking"])
    x = ev / "windows-x64-msi"
    tgr.write(x / "variant.json", {"job": "candidate", "variant": "windows-x64 (msi)", "candidate_run_id": "1", "steps": {}, "installer_sha256": "a" * 64})
    report = WAR.judge(MANIFEST, ev, SOURCES, "999")
    assert report["verdict"] == "NOT QUALIFIED"


def test_the_command_line_exit_status(tmp_path):
    ev = arm64_evidence(tmp_path)
    args = ["--evidence", str(ev), "--source-run", "999", "--out", str(tmp_path / "out.json")]
    for s in SOURCES:
        args += ["--upgrade-from", s]
    assert WAR.main(args) == 0 and json.loads((tmp_path / "out.json").read_text())["verdict"] == "QUALIFIED"
    assert WAR.main(args[:-2] + ["--source-run", "1"]) == 1
    assert WAR.main(["--evidence", str(ev), "--upgrade-from", "r0prime-v9.9.9"]) == 2


# ── the workflow: seven variants and their retention as they were; the arm64 jobs run the same steps ─────────────────────────────────

def test_the_seven_variants_and_their_retention_job_are_unchanged():
    text = ACCEPTANCE.read_text(encoding="utf-8")
    assert re.findall(r"- \{name: ([^,]+\([^)]*\)), runner:", text) == MANIFEST["variants"]          # what test_gate_retention reads: the seven, no arm64 row
    j = jobs()
    assert [r["name"] for r in j["candidate"]["strategy"]["matrix"]["include"]] == MANIFEST["variants"]
    assert [r["name"] for r in j["upgrade"]["strategy"]["matrix"]["variant"]] == MANIFEST["variants"]
    assert j["upgrade"]["strategy"]["matrix"]["from"] == MANIFEST["upgrade_from"]
    ret = j["retention"]
    assert ret["needs"] == ["candidate", "upgrade"]
    assert [s.get("with", {}).get("pattern") for s in ret["steps"] if "download-artifact" in str(s.get("uses"))] == ["{candidate,upgrade}-*"]
    assert any(s.get("run") == "python3 -I packaging/acceptance/gate_retention.py --scope ci --evidence evidence --out gate-retention.json" for s in ret["steps"])


def expand(pattern):
    m = re.search(r"\{([^}]*)\}", pattern)
    return [pattern] if not m else [q for alt in m.group(1).split(",") for q in expand(pattern[:m.start()] + alt + pattern[m.end():])]


def test_the_arm64_evidence_never_reaches_the_seven_variant_retention():
    j = jobs()
    for name in ("candidate", "upgrade"):
        ups = [s for s in j[name]["steps"] if "upload-artifact" in str(s.get("uses"))]
        assert ups and all(s["with"]["name"] == "${{ github.job }}-${{ strategy.job-index }}" for s in ups), name
    ret = next(s["with"]["pattern"] for s in j["retention"]["steps"] if "download-artifact" in str(s.get("uses")))
    arm = next(s["with"]["pattern"] for s in j["arm64-retention"]["steps"] if "download-artifact" in str(s.get("uses")))
    for i in range(4):
        for job in ("candidate", "upgrade"):
            assert any(fnmatch(f"{job}-{i}", p) for p in expand(ret)) and not any(fnmatch(f"{job}-{i}", p) for p in expand(arm))
            assert any(fnmatch(f"arm64-{job}-{i}", p) for p in expand(arm)) and not any(fnmatch(f"arm64-{job}-{i}", p) for p in expand(ret))


def test_the_arm64_jobs_run_exactly_the_same_steps_and_only_with_their_inputs():
    text = ACCEPTANCE.read_text(encoding="utf-8")
    assert "steps: &candidate_steps" in text and "steps: *candidate_steps" in text and "steps: &upgrade_steps" in text and "steps: *upgrade_steps" in text
    j = jobs()
    assert j["arm64-candidate"]["steps"] == j["candidate"]["steps"] and j["arm64-upgrade"]["steps"] == j["upgrade"]["steps"]
    inputs = yaml.safe_load(text)[True]["workflow_dispatch"]["inputs"]
    for k in ("windows_arm64_source_run_id", "windows_arm64_source_artifact"):
        assert inputs[k]["default"] == "" and inputs[k]["required"] is False
    for name in ("arm64-candidate", "arm64-upgrade"):
        assert j[name]["if"] == "inputs.windows_arm64_source_run_id != ''"
        assert j[name]["env"]["WIN_SRC_RUN"] == "${{ inputs.windows_arm64_source_run_id }}"
        assert j[name]["env"]["WIN_SRC_ARTIFACT"] == "${{ inputs.windows_arm64_source_artifact }}"
    rows = j["arm64-candidate"]["strategy"]["matrix"]["include"] + j["arm64-upgrade"]["strategy"]["matrix"]["variant"]
    assert {r["runner"] for r in rows} == {"windows-11-arm"} and {r["name"] for r in rows} == set(ARM)
    assert all(r.get("arch") == "arm64" for r in j["arm64-candidate"]["strategy"]["matrix"]["include"])
    assert not any("arch" in r for r in j["candidate"]["strategy"]["matrix"]["include"])      # an arm64-only step is skipped on the seven
    assert j["arm64-retention"]["needs"] == ["arm64-candidate", "arm64-upgrade"] and "always()" in j["arm64-retention"]["if"]
    assert any("scripts/release/windows_arm64_retention.py" in str(s.get("run")) and '--source-run "$ARM64_RUN"' in str(s.get("run"))
               for s in j["arm64-retention"]["steps"])


def test_the_arm64_only_steps_say_so_and_check_the_architecture():
    steps = jobs()["candidate"]["steps"]
    arm_only = [s for s in steps if "matrix.arch == 'arm64'" in str(s.get("if", ""))]
    assert len(arm_only) == 4
    arch = next(s for s in steps if s.get("id") == "arch-windows-arm64")
    assert arch["if"] == "runner.os == 'Windows' && matrix.arch == 'arm64'"
    assert "PROCESSOR_ARCHITECTURE" in arch["run"] and "0xAA64" in arch["run"]
    for exe in ("redevops-sidecar.exe", "agentic-r0prime.exe", "rails-mcp.exe"):
        assert exe in arch["run"]
    ids = [s.get("id") for s in steps]
    assert ids.index("arch-windows-arm64") < ids.index("registry-installed-windows")
    assert "arch-windows-arm64" not in {s["id"] for s in MANIFEST["candidate_steps"]}           # the seven-variant list does not name it
    launcher = next(s for s in steps if "edgedriver" in str(s.get("run")))
    # arm64: the pinned arm64 msedgedriver of the Fixed Version runtime (tests/test_webview2_fixed_runtime.py); x64: the evergreen runtime's win64 one
    arm, x64 = launcher["run"].split("} else {")
    assert "$env:WV2_FIXED_OUT" in arm and launcher["env"]["WV2_DRIVER_URL"].endswith("/edgedriver_arm64.zip")
    assert "edgedriver_win64.zip" in x64 and "arm64" not in x64
    for s in arm_only:
        if "uses" in s:
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", s["uses"]), s["uses"]


def test_the_previous_arm64_installers_are_pinned_on_the_public_host_by_sha256():
    rows = pinned()
    assert len(rows) == 2 * len(SOURCES) and all(len(r) == 4 for r in rows)
    assert {(t, k) for t, k, _, _ in rows} == {(t, k) for t in SOURCES for k in ("msi", "nsis")}
    for tag, kind, url, sha in rows:
        assert url.startswith("https://pub-076acd67e3f640a68d13f0b1b3029486.r2.dev/") and re.fullmatch(r"[0-9a-f]{64}", sha)
        assert url.endswith("_arm64_en-US.msi" if kind == "msi" else "_arm64-setup.exe")
    assert set(SOURCES) <= set(MANIFEST["upgrade_from"])
    j = jobs()
    assert j["arm64-upgrade"]["strategy"]["matrix"]["from"] == SOURCES
    assert j["arm64-upgrade"]["env"]["ARM64_PREVIOUS"] == j["arm64-candidate"]["env"]["ARM64_PREVIOUS"] == j["arm64-retention"]["env"]["ARM64_PREVIOUS"]
    assert all(s in j["arm64-candidate"]["env"]["FROM"] for s in SOURCES)


def snippet(job="candidate"):
    run = next(s["run"] for s in jobs()[job]["steps"] if "# arm64-previous: begin" in str(s.get("run")))
    body = run[run.index("# arm64-previous: begin"):run.index("# arm64-previous: end")]
    return "\n".join(l.strip() for l in body.splitlines())


@pytest.mark.parametrize("job", ["candidate", "upgrade"])
def test_a_previous_arm64_installer_that_is_not_the_pinned_bytes_is_refused(tmp_path, job):
    if not shutil.which("curl"):
        pytest.skip("curl is not available")
    src = tmp_path / "Agentic.Apps.R0-prime_0.1.11_arm64_en-US.msi"
    src.write_bytes(b"the published arm64 msi")
    good = hashlib.sha256(src.read_bytes()).hexdigest()
    code = snippet(job).replace("--proto '=https' ", "")            # the test serves the file from disk (file://); the workflow takes https only
    assert "--proto '=https'" in snippet(job)

    def run(sha, kind="msi", frm="r0prime-v0.1.12"):
        work = tmp_path / f"w-{sha[:6]}-{kind}-{frm}"
        (work / "prev").mkdir(parents=True)
        env = {"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "FROM": frm, "KIND": kind,
               "ARM64_PREVIOUS": f"r0prime-v0.1.12 msi file://{src} {sha}\nr0prime-v0.1.12 nsis file://{src} {'0' * 64}\n"}
        return subprocess.run(["bash", "-ec", code], cwd=work, env=env, capture_output=True, text=True), work

    ok, work = run(good)
    assert ok.returncode == 0, ok.stderr and (work / "prev" / src.name).read_bytes() == src.read_bytes()
    bad, work = run(good, kind="nsis")
    assert bad.returncode != 0 and "refused" in bad.stdout and not any((work / "prev").iterdir())
    missing, _ = run(good, frm="r0prime-v0.1.8")
    assert missing.returncode != 0 and "no published Windows arm64 msi installer is pinned" in missing.stdout


# ── the GHCR publication ────────────────────────────────────────────────────────────────────────────────────────────────────────────

def layout(directory: Path, ann=None):
    layers = [{"mediaType": ODA.LAYER_TYPE, "digest": "sha256:" + ODA.sha256_file(p), "size": p.stat().st_size, "annotations": {ODA.TITLE: p.name}}
              for p in sorted(directory.iterdir())]
    return {"schemaVersion": 2, "mediaType": ODA.MANIFEST_TYPE, "artifactType": ODA.ARTIFACT_TYPE, "config": dict(ODA.EMPTY_CONFIG), "layers": layers,
            "annotations": (ann or {}).get("$manifest", {})}


def test_the_oci_layout_is_exactly_the_files(tmp_path):
    d = tmp_path / "oci"
    d.mkdir()
    (d / "Agentic Apps R0-prime_0.1.12_arm64_en-US.msi").write_bytes(b"msi")
    (d / "release-manifest.json").write_text("{}")
    ann = ODA.annotations("0.1.12", "Agentic Apps R0-prime 0.1.12 (windows-arm64)", "d" * 40, created="2026-12-28T00:00:00Z")
    assert set(ann["$manifest"]) == {"org.opencontainers.image." + k for k in ("created", "description", "revision", "source", "title", "version")}
    assert ODA.RELEASE_KEY_FPR in ann["$manifest"]["org.opencontainers.image.description"]
    m = layout(d, ann)
    assert ODA.problems(m, d) == [] and ODA.problems(m, d, ann) == []
    for change, text in ((lambda m: m.update(artifactType="x"), "artifactType"), (lambda m: m["config"].update(size=3), "empty descriptor"),
                         (lambda m: m["layers"].pop(), "the layers are not the files"), (lambda m: m["layers"].append(copy.deepcopy(m["layers"][0])), "two layers with one title"),
                         (lambda m: m["layers"][0].update(digest="sha256:" + "0" * 64), "sha256 or size"), (lambda m: m["layers"][0].update(mediaType="x"), "not application/octet-stream"),
                         (lambda m: m["annotations"].update({ODA.TITLE: "other"}), "annotations")):
        bad = copy.deepcopy(m)
        change(bad)
        assert any(text in p for p in ODA.problems(bad, d, ann)), text
    (d / "extra.txt").write_text("x")
    assert any("not in the artifact ['extra.txt']" in p for p in ODA.problems(m, d))


def test_the_oci_commands(tmp_path, capsys):
    d = tmp_path / "oci"
    d.mkdir()
    (d / "a.msi").write_bytes(b"msi")
    out = tmp_path / "ann.json"
    assert ODA.main(["annotations", "--version", "0.1.12", "--title", "t", "--revision", "d" * 40, "--out", str(out)]) == 0
    ann = json.loads(out.read_text())
    (tmp_path / "m.json").write_text(json.dumps(layout(d, ann)))
    assert ODA.main(["check", "--oci-manifest", str(tmp_path / "m.json"), "--dir", str(d), "--annotations", str(out)]) == 0
    (d / "a.msi").write_bytes(b"other")
    assert ODA.main(["check", "--oci-manifest", str(tmp_path / "m.json"), "--dir", str(d)]) == 1
    assert "OCI ARTIFACT REFUSED" in capsys.readouterr().err


def oci_steps():
    return jobs(OCI)["desktop"]["steps"]


def index(steps, needle):
    return next(i for i, s in enumerate(steps) if needle in str(s.get("run", "")) or needle in str(s.get("name", "")))


def test_the_oci_workflow_is_a_confirmed_dispatch_from_release_0_6_0_in_the_release_environment():
    doc = yaml.safe_load(OCI.read_text(encoding="utf-8"))
    assert set(doc[True]) == {"workflow_dispatch"} and set(doc[True]["workflow_dispatch"]["inputs"]) == {"release_tag", "arm64_signing_run_id", "confirm"}
    assert doc["permissions"] == {"contents": "read"}
    job = doc["jobs"]["desktop"]
    assert list(doc["jobs"]) == ["desktop"] and job["environment"] == "release"
    assert job["permissions"] == {"contents": "read", "actions": "read", "packages": "write"}
    first = job["steps"][0]["run"]
    assert '[ "$CONFIRM" = "PUBLISH OCI $TAG desktop $RUN_ID" ]' in first and '[ "$GITHUB_REF" = "refs/heads/release/0.6.0" ]' in first
    for s in job["steps"]:
        if "uses" in s:
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", s["uses"]), s["uses"]
    text = OCI.read_text(encoding="utf-8")
    assert "set -x" not in text and "--force" not in text and "oras manifest delete" not in text and "oras tag" not in text
    assert "snap" not in "".join(str(s.get("run", "")) for s in job["steps"]).lower()          # the Snap Store distributes snaps: never pushed here


def test_every_tag_is_verified_before_any_push():
    steps = oci_steps()
    install = steps[index(steps, "Install oras")]
    assert re.fullmatch(r"[0-9a-f]{64}", install["env"]["ORAS_SHA256"]) and "sha256sum -c -" in install["run"]
    assert "releases/download/v1.5.0/oras_1.5.0_linux_amd64.tar.gz" in install["run"]
    push = index(steps, "oras push")
    order = [index(steps, n) for n in ("check_freeze.py --require-frozen --group windows", "check-distribution-gate.py", "source_commit_published",
                                       "release_manifest.py validate", "--arm64-signing-run-id", "--channel ghcr", "sha256sum --check --strict SHA256SUMS",
                                       "verify_signed.py sshsig", "release_manifest.py oci-check", "oci_desktop_artifact.py plan", "oci_desktop_artifact.py source-check",
                                       "release_state.py check --channel ghcr", "privacy_scan.py scan --require-open --require-denylist", "Install oras",
                                       "refuse to overwrite any existing tag")]
    assert order == sorted(order) and order[-1] == push - 1
    assert sum("oras push" in str(s.get("run", "")) for s in steps) == 1                  # one push step, after every gate
    before = steps[push - 1]["run"]
    assert 'oras repo tags --registry-config "$RUNNER_TEMP/anonymous.json"' in before and "oci_desktop_artifact.py check" in before
    assert "for d in stage/*" in before and "refused=1" in before and '[ "$refused" -eq 0 ]' in before and "NOTHING is pushed" in before
    p = steps[push]
    assert p["id"] == "push" and "--password-stdin" in p["run"] and '< "$RUNNER_TEMP/to-push.txt"' in p["run"]
    assert "oras logout" in p["run"] and 'rm -f "$RUNNER_TEMP/push-auth.json"' in p["run"]
    back = steps[push + 1]
    assert "steps.push.outcome" in back["if"] and "for d in stage/*" in back["run"] and "anonymous.json" in back["run"] and "oras pull" in back["run"]
    assert '[ "$GOT" = "$WANT" ]' in back["run"] and "scanned.sha256" in back["run"]
    scan = steps[index(steps, "privacy_scan.py scan")]
    assert scan["env"]["PRIVACY_DENYLIST"] == "${{ secrets.PRIVACY_DENYLIST }}" and "stage/*/*" in scan["run"]
    text = OCI.read_text(encoding="utf-8")
    assert text.count("secrets.") == 1 and "ghcr.io/redevops-io/agentic-apps-desktop" in text


def test_the_release_groups_are_mirrored_from_the_published_release_and_the_tags_are_exactly_the_set():
    steps = oci_steps()
    g4 = steps[index(steps, "verify_signed.py sshsig")]["run"]
    assert 'gh_release_download.sh "$TAG"' in g4 and "release-manifest.json.sig" in g4
    assert "cmp -s signed/release-signing-key.pub packaging/signing/release-signing-key.pub" in g4
    srcs = steps[index(steps, "--arm64-signing-run-id")]["run"]
    assert '[ "$run" = "$RUN_ID" ]' in srcs
    dl = steps[index(steps, "gh run download")]["run"]
    assert 'gh run download "$RUN_ID" --repo "$GITHUB_REPOSITORY" -n arm64-store-track' in dl and '--into "stage/$GROUP" --channel ghcr' in dl
    mirror = steps[index(steps, "oci_desktop_artifact.py plan")]["run"]
    assert "oci_desktop_artifact.py assets --signed-manifest signed/release-manifest.json" in mirror and 'gh_release_download.sh "$TAG"' in mirror
    assert "release_manifest.py oci-tags" in mirror and 'diff "$RUNNER_TEMP/want-tags.txt" "$RUNNER_TEMP/have-tags.txt"' in mirror
    state = steps[index(steps, "release_state.py check --channel ghcr")]["run"]
    assert '"${INSTALLERS[@]}"' in state and "release-evidence" in state and "dl/signed-containers-final/EVIDENCE.txt" in state


# ── the mirror plan: the published release's files, verified against the owner-signed manifest ──────────────────────────────────────

def mirror_world(tmp_path, version="0.1.12"):
    names = {"macos": [f"Agentic Apps R0-prime_{version}_aarch64.dmg"], "windows": [f"Agentic Apps R0-prime_{version}_x64-setup.exe", f"Agentic Apps R0-prime_{version}_x64_en-US.msi"],
             "linux": [f"Agentic Apps R0-prime_{version}_amd64.deb", f"Agentic Apps R0-prime_{version}_amd64.AppImage", f"Agentic Apps R0-prime_{version}_arm64.deb",
                       f"Agentic Apps R0-prime_{version}_aarch64.AppImage"]}
    rel = tmp_path / "release-files"
    rel.mkdir()

    def entry(name):
        body = ("bytes of " + name).encode()
        (rel / ODA.release_asset_name(name)).write_bytes(body)
        return {"name": name, "sha256": hashlib.sha256(body).hexdigest(), "size": len(body)}
    signed = {"schema": "redevops.release-manifest/1", "release": "0.6.0", "release_commit": "d" * 40,
              "platforms": {k: [entry(n) for n in v] for k, v in names.items()},
              "sbom": [entry(f"sbom-{t}.cdx.json") for t in ODA.RELEASE_TAGS],
              "ghcr_artifacts": {"windows-arm64": [{"name": "Agentic Apps R0-prime_0.1.12_arm64-setup.exe", "sha256": "e" * 64, "size": 1}]}}
    sd = tmp_path / "signed"
    sd.mkdir()
    (sd / "release-manifest.json").write_text(json.dumps(signed))
    (sd / "release-manifest.json.sig").write_text("sig")
    (sd / "release-signing-key.pub").write_text("key")
    return signed, sd, rel


def test_the_mirror_plan_writes_one_directory_per_platform_tag_in_the_0_6_1_layout(tmp_path):
    signed, sd, rel = mirror_world(tmp_path)
    into = tmp_path / "stage"
    written = ODA.plan(sd / "release-manifest.json", sd, "0.1.12", rel, into)
    assert written == ["macos-arm64", "windows-x64", "linux-amd64", "linux-arm64", "manifest"]
    files = {d.name: sorted(p.name for p in d.iterdir()) for d in into.iterdir()}
    assert files["manifest"] == sorted(ODA.MANIFEST_FILES)
    assert files["macos-arm64"] == sorted(["Agentic Apps R0-prime_0.1.12_aarch64.dmg", "sbom-macos-arm64.cdx.json", *ODA.MANIFEST_FILES])
    assert files["windows-x64"] == sorted(["Agentic Apps R0-prime_0.1.12_x64-setup.exe", "Agentic Apps R0-prime_0.1.12_x64_en-US.msi", "sbom-windows-x64.cdx.json", *ODA.MANIFEST_FILES])
    assert files["linux-amd64"] == sorted(["Agentic Apps R0-prime_0.1.12_amd64.deb", "Agentic Apps R0-prime_0.1.12_amd64.AppImage", "sbom-linux-amd64.cdx.json", *ODA.MANIFEST_FILES])
    assert files["linux-arm64"] == sorted(["Agentic Apps R0-prime_0.1.12_arm64.deb", "Agentic Apps R0-prime_0.1.12_aarch64.AppImage", "sbom-linux-arm64.cdx.json", *ODA.MANIFEST_FILES])
    for tag in written:                                                          # each directory is exactly one artifact of the layout
        assert ODA.problems(layout(into / tag), into / tag) == []
    assert sorted(Path(p).name for p in ODA.installers(into)) == sorted(n for k in ("linux-amd64", "linux-arm64", "macos-arm64", "windows-x64") for n in files[k]
                                                                        if not n.startswith(("sbom-", "release-")))
    with pytest.raises(ValueError, match="exists already"):                         # never written over
        ODA.plan(sd / "release-manifest.json", sd, "0.1.12", rel, into)


@pytest.mark.parametrize("change,text", [
    (lambda s, rel: (rel / "Agentic.Apps.R0-prime_0.1.12_arm64.deb").unlink(), "is not on the published release"),
    (lambda s, rel: (rel / "sbom-macos-arm64.cdx.json").unlink(), "is not on the published release"),
    (lambda s, rel: (rel / "Agentic.Apps.R0-prime_0.1.12_x64_en-US.msi").write_bytes(b"other"), "is not the file the signed manifest names"),
    (lambda s, rel: s["platforms"]["windows"][0].update(sha256="0" * 64), "is not the file the signed manifest names"),
    (lambda s, rel: s["platforms"]["windows"][0].update(size=1), "is not the file the signed manifest names"),
    (lambda s, rel: s["platforms"].pop("macos"), "macos-arm64: the signed release-manifest.json names no installer"),
    (lambda s, rel: s["platforms"]["macos"].append({"name": "Agentic Apps R0-prime_0.1.12_x64.dmg", "sha256": "0" * 64, "size": 1}), "has no platform tag"),
    (lambda s, rel: s["platforms"]["windows"].append({"name": "Agentic Apps R0-prime_0.1.12_arm64-setup.exe", "sha256": "0" * 64, "size": 1}), "has no platform tag"),
    (lambda s, rel: s["platforms"].update(snap=[{"name": "railsapps_0.1.12_amd64.snap", "sha256": "0" * 64, "size": 1}]), "has no platform tag"),
    (lambda s, rel: s["sbom"].append({"name": "sbom-windows-arm64.cdx.json", "sha256": "0" * 64, "size": 1}), "is the SBOM of no platform tag"),
    (lambda s, rel: s.update(schema="redevops.release-manifest/2"), "not schema redevops.release-manifest/1"),
])
def test_the_mirror_plan_refuses_and_writes_nothing(tmp_path, change, text):
    signed, sd, rel = mirror_world(tmp_path)
    change(signed, rel)
    (sd / "release-manifest.json").write_text(json.dumps(signed))
    with pytest.raises(ValueError, match=re.escape(text)):
        ODA.plan(sd / "release-manifest.json", sd, "0.1.12", rel, tmp_path / "stage")
    assert not (tmp_path / "stage").exists()


def test_the_mirror_plan_refuses_installers_of_another_version_and_a_foreign_manifest(tmp_path):
    signed, sd, rel = mirror_world(tmp_path, version="0.1.11")
    with pytest.raises(ValueError, match="is not an installer of app version 0.1.12"):
        ODA.plan(sd / "release-manifest.json", sd, "0.1.12", rel, tmp_path / "stage")
    other = tmp_path / "other.json"
    other.write_text(json.dumps({**signed, "release": "x"}))
    with pytest.raises(ValueError, match="another release-manifest.json"):
        ODA.plan(other, sd, "0.1.11", rel, tmp_path / "stage")
    assert not (tmp_path / "stage").exists()


def test_the_mirror_commands(tmp_path, capsys):
    signed, sd, rel = mirror_world(tmp_path)
    assert ODA.main(["assets", "--signed-manifest", str(sd / "release-manifest.json")]) == 0
    assets = capsys.readouterr().out.split("\n")
    assert "Agentic.Apps.R0-prime_0.1.12_x64_en-US.msi" in assets and "sbom-linux-arm64.cdx.json" in assets and not any(" " in a for a in assets)
    assert not any("arm64-setup.exe" in a for a in assets)                         # windows-arm64 is never a file of the release
    args = ["plan", "--signed-manifest", str(sd / "release-manifest.json"), "--signed-dir", str(sd), "--version", "0.1.12", "--release-files", str(rel)]
    assert ODA.main(args + ["--into", str(tmp_path / "stage")]) == 0
    (rel / "sbom-linux-amd64.cdx.json").unlink()
    assert ODA.main(args + ["--into", str(tmp_path / "stage2")]) == 1
    assert "OCI MIRROR REFUSED" in capsys.readouterr().err and not (tmp_path / "stage2").exists()


def test_the_real_signed_manifest_of_the_last_release_maps_onto_the_four_release_tags():
    # the shape verify_signed.py release-manifest writes (r0prime-v0.1.12, app 0.1.11), names only
    signed = {"schema": "redevops.release-manifest/1", "platforms": {
        "linux": [{"name": n} for n in ("Agentic Apps R0-prime_0.1.11_aarch64.AppImage", "Agentic Apps R0-prime_0.1.11_amd64.AppImage",
                                        "Agentic Apps R0-prime_0.1.11_amd64.deb", "Agentic Apps R0-prime_0.1.11_arm64.deb")],
        "macos": [{"name": "Agentic Apps R0-prime_0.1.11_aarch64.dmg"}],
        "windows": [{"name": "Agentic Apps R0-prime_0.1.11_x64-setup.exe"}, {"name": "Agentic Apps R0-prime_0.1.11_x64_en-US.msi"}]},
        "sbom": [{"name": f"sbom-{t}.cdx.json"} for t in ("linux-amd64", "linux-arm64", "macos-arm64", "windows-x64")]}
    by_tag, problems = ODA.entries(signed)
    assert problems == [] and {t: len(v) for t, v in by_tag.items()} == {"macos-arm64": 2, "windows-x64": 3, "linux-amd64": 3, "linux-arm64": 3}
