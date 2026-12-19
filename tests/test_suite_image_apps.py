"""scripts/release/suite_image_apps.py: the build-time half of the community-suite exclusion. A suite image (an OCI layout as buildx
writes it) passes only when it carries its own suite's apps and no excluded app anywhere. Synthetic layouts only; nothing is built."""
from __future__ import annotations

import gzip
import hashlib
import importlib.util
import io
import json
import tarfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
GATE = ROOT / "scripts" / "release" / "suite_image_apps.py"


def _gate():
    spec = importlib.util.spec_from_file_location("suite_image_apps", GATE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _tar(paths, compress=True) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for p in paths:
            info = tarfile.TarInfo(p)
            data = b"x"
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    raw = buf.getvalue()
    return gzip.compress(raw, mtime=0) if compress else raw


def _layout(tmp_path, platforms: dict, layer_type="application/vnd.oci.image.layer.v1.tar+gzip") -> Path:
    """platforms: {"linux/amd64": [[paths of layer 1], [paths of layer 2]], ...} -> an OCI layout tar with one index of them."""
    blobs = {}

    def put(data: bytes) -> dict:
        d = "sha256:" + hashlib.sha256(data).hexdigest()
        blobs[d] = data
        return {"digest": d, "size": len(data)}

    entries = []
    for platform, layers in platforms.items():
        os_, arch = platform.split("/")
        config = put(json.dumps({"architecture": arch, "os": os_}).encode())
        man = {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
               "config": {"mediaType": "application/vnd.oci.image.config.v1+json", **config},
               "layers": [{"mediaType": layer_type, **put(_tar(paths, compress="gzip" in layer_type))} for paths in layers]}
        entries.append({"mediaType": man["mediaType"], **put(json.dumps(man).encode()), "platform": {"os": os_, "architecture": arch}})
    index = {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json", "manifests": entries}
    top = {"schemaVersion": 2, "manifests": [{"mediaType": index["mediaType"], **put(json.dumps(index).encode())}]}
    out = tmp_path / "layout.tar"
    with tarfile.open(out, "w") as t:
        for name, data in [("index.json", json.dumps(top).encode()), ("oci-layout", b'{"imageLayoutVersion": "1.0.0"}'),
                           *((f"blobs/sha256/{d.split(':')[1]}", b) for d, b in blobs.items())]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return out


BASE = ["usr/local/bin/python3", "app/agentic_os/__init__.py"]
FINANCE = ["app/apps/_suite-server/serve.py", "app/apps/billing/core.py", "app/apps/books/core.py", "app/apps/SUITE"]


def _run(tmp_path, platforms, suite="finance", **kw) -> int:
    return _gate().main([str(_layout(tmp_path, platforms, **kw)), "--suite", suite])


def test_a_finance_image_with_only_its_apps_passes(tmp_path):
    assert _run(tmp_path, {"linux/amd64": [BASE, FINANCE], "linux/arm64": [BASE, FINANCE]}) == 0


@pytest.mark.parametrize("extra", [
    "app/apps/video-ad/operator.py",                                         # the excluded app as an app folder
    "usr/local/lib/python3.12/site-packages/video_ad/__init__.py",          # its module form, anywhere
    "usr/local/lib/python3.12/site-packages/video_ad.py",
    "usr/local/lib/python3.12/site-packages/video_ad-0.1.dist-info/METADATA",
    "usr/local/lib/python3.12/site-packages/video_ad.cpython-312-x86_64-linux-gnu.so",
    "usr/local/lib/python3.12/site-packages/video_ad_engine/__init__.py",   # a module that continues with `_`
    "app/apps/.wh.video-ad",                                                 # even a whiteout: an earlier layer held it
    "src/apps/Video-Ad/x.py",                                                # any case, any depth
    "app/apps/support/core.py",                                              # another suite's app
    "app/apps/notes.txt",                                                    # anything else in /app/apps
])
def test_an_excluded_app_or_another_suites_app_fails_the_gate(tmp_path, extra):
    assert _run(tmp_path, {"linux/amd64": [BASE, FINANCE], "linux/arm64": [BASE, FINANCE + [extra]]}) == 1


@pytest.mark.parametrize("name", ["video-adapter/x.py", "app/agentic_os/video.py", "usr/share/doc/ad/README"])
def test_names_that_only_look_alike_pass(tmp_path, name):
    assert _run(tmp_path, {"linux/amd64": [BASE + [name], FINANCE]}) == 0


def test_an_image_without_the_suite_server_is_not_a_pass(tmp_path):
    assert _run(tmp_path, {"linux/amd64": [BASE, ["app/apps/billing/core.py"]]}) == 1


def test_an_unreadable_layer_or_an_empty_layout_is_refused(tmp_path):
    assert _run(tmp_path, {"linux/amd64": [BASE, FINANCE]}, layer_type="application/vnd.oci.image.layer.v1.tar+zstd") == 1
    assert _run(tmp_path, {}) == 1
    assert _gate().main([str(_layout(tmp_path, {"linux/amd64": [FINANCE]})), "--suite", "not-a-suite"]) == 1


def test_the_publish_workflow_runs_the_gate_before_anything_is_pushed():
    doc = yaml.safe_load((ROOT / ".github" / "workflows" / "oci-suite-release.yml").read_text(encoding="utf-8"))
    steps = next(j for j in doc["jobs"].values() if any("suite_image_apps.py" in str(s.get("run", "")) for s in j.get("steps", [])))["steps"]
    names = [s.get("name", "") for s in steps]
    gate = next(i for i, s in enumerate(steps) if "suite_image_apps.py" in str(s.get("run", "")))
    built = next(i for i, n in enumerate(names) if n.startswith("Privacy gate 1 of 3"))
    pushed = next(i for i, n in enumerate(names) if n.startswith("Build and push"))
    assert built < gate < pushed
    assert steps[gate]["run"].strip() == 'python3 -I scripts/release/suite_image_apps.py "$RUNNER_TEMP/gate.image.tar" --suite "$SUITE"'
