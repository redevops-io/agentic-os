"""Offline single-file replay on three known, already fixed repository findings.

Run with PYTHONPATH=.:apps and the project's Python. Nothing in the historical
application is executed. Only fixed checks from the trusted current checkout run.
"""
from __future__ import annotations

import argparse
import ast
import importlib
import json
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

from agentic_os._platform.child_env import child_environment
from agentic_os.app.llm_settings import load_llm_settings

review = importlib.import_module("edge-sentinel.repair_review")
ROOT = Path(__file__).resolve().parents[1]

# First selector is the independent detector for the supplied finding. All listed
# checks must execute on the same artifact. No command or selector comes from a model.
CASES = {
    "remove-retired-metadata": (
        "fcb5f42864d3b3c114a83a1ed7083c0a405787dc", "tests/test_chart_security_defaults.py",
        ["TestStaticDefaults::test_chart_metadata_does_not_advertise_a_vulnerable_app_version"]),
    "restrict-publish": (
        "5e1ad2611804df88c1600699e9a1bd8aa35d9c1a", "tests/test_compose_loopback_default.py",
        [f"test_{case}[docker-compose.yml]" for case in (
            "every_published_port_goes_through_the_bind_address_variable", "unset_variable_resolves_to_loopback",
            "explicit_opt_in_widens_it_and_only_it", "no_literal_all_interfaces_binding_or_short_form_port")]),
    "isolate-settings": (
        "3bf05c1758d0f0e4f8f2ed2d8172727613e55639", "tests/test_app_env_not_exported.py",
        ["test_no_app_module_reads_a_credential_from_the_environment_or_exports_its_env_file[edge-sentinel]",
         "test_the_guard_catches_a_direct_read"]),
}


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, env=child_environment(home=False),
                          stdout=subprocess.PIPE, timeout=20, check=True).stdout


def save(path, data):
    path.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n")


def native_check(tree, path, kind):
    """Interpret only the pinned artifact. No cluster, Docker daemon, registry or credential is needed."""
    tool = {"configuration": "helm", "infrastructure": "docker-compose", "application": sys.executable}[kind]
    executable = shutil.which(tool)
    if not executable:
        return {"tool": tool, "state": "unavailable"}
    env = child_environment(home=False, extra={"HOME": str(tree)})
    if kind == "infrastructure":
        # The Compose file requires a nonempty variable even for offline rendering.
        env["PERMISSIONS_KEY"] = "0" * 32

    def run(*args):
        return subprocess.run([executable, *args], cwd=tree, env=env, check=True, timeout=40,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout

    try:
        if kind == "configuration":
            version = run("version", "--short").decode().strip()
            observed = yaml.safe_load(run("show", "chart", str(path.parent))).get("appVersion")
            matches = not observed
        elif kind == "infrastructure":
            version = run("version", "--short").decode().strip()
            rendered = json.loads(run("-f", str(path), "config", "--format", "json"))
            ports = rendered["services"]["control-plane"]["ports"]
            observed = [port.get("host_ip") for port in ports if str(port["published"]) == "8080"]
            matches = observed == ["127.0.0.1"]
        else:
            version = platform.python_version()
            run("-I", "-m", "py_compile", str(path))
            observed, matches = "compiled", True
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, yaml.YAMLError):
        return {"tool": tool, "state": "failed"}
    return {"tool": Path(tool).name, "version": version, "state": "completed",
            "observation": observed, "matches": matches}


def check(repair, content, directory):
    revision, test_module, nodes = CASES[repair]
    spec = review.REPAIRS[repair]
    build = review.build_id(revision, spec.path, content)
    checks = (ROOT / test_module).read_bytes()
    start = time.monotonic()
    gaps = []
    with tempfile.TemporaryDirectory(prefix="sentinel-check-") as tmp:
        tree = Path(tmp)
        artifact, suite = tree / spec.path, tree / test_module
        for path, data in ((artifact, content), (suite, checks)):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        if spec.kind == "application":
            ast.parse(content)
        else:
            yaml.safe_load(content)
        native = native_check(tree, artifact, spec.kind)
        if native["state"] != "completed":
            gaps.append("native_" + native["state"])
        # Disallow ambient pytest plugins and never inherit credentials. Historical
        # sources are only read as data by this known list of repository checks.
        result = subprocess.run([sys.executable, "-I", "-m", "pytest", "-q", "--noconftest",
                                 "-p", "no:cacheprovider", "--junitxml=result.xml",
                                 *(test_module + "::" + node for node in nodes)], cwd=tree,
                                env=child_environment(home=False, extra={"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}),
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90)
        if artifact.read_bytes() != content or suite.read_bytes() != checks:
            gaps.append("source_changed")
        xml = tree / "result.xml"
        raw = xml.read_bytes() if xml.exists() else b"<testsuites/>"
        (directory / "tests.xml").write_bytes(raw)
        (directory / "output.txt").write_bytes(result.stdout)
    tests = ET.fromstring(raw).findall(".//testcase")
    names = [row.attrib["name"] for row in tests]
    failures = [row.attrib["name"] for row in tests if row.find("failure") is not None]
    errors = [row.attrib["name"] for row in tests if row.find("error") is not None]
    if sorted(names) != sorted(n.split("::")[-1] for n in nodes):
        gaps.append("missing_checks")
    if any(row.find("skipped") is not None for row in tests):
        gaps.append("skipped")
    if result.returncode != int(bool(failures)):
        gaps.append("runner_exit")
    if spec.kind != "application" and native["state"] == "completed":
        if native["matches"] == (nodes[0].split("::")[-1] in failures):
            gaps.append("conflicting_native_readback")
    # Only the mapped assertion can establish the original finding.
    finding = [spec.rule, spec.path, spec.subject]
    report = dict(revision=revision, source_tree=git("rev-parse", revision + "^{tree}").decode().strip(),
                  build=build, artifact_sha256=review.digest(content), scope=spec.path, check=spec.check,
                  engine=[pytest.__version__, platform.python_version(), yaml.__version__, native.get("version")],
                  native=native,
                  database=review.digest(checks), tests=names, failures=failures, errors=errors,
                  coverage="partial" if gaps or errors else "complete", gaps=gaps,
                  findings=[finding] if nodes[0].split("::")[-1] in failures else [],
                  receipt=review.digest(raw), elapsed_seconds=round(time.monotonic() - start, 6))
    save(directory / "report.json", report)
    return report


def trial(repair, root, use_model):
    revision, _, _ = CASES[repair]
    spec = review.REPAIRS[repair]
    source = git("show", revision + ":" + spec.path)
    directory = root / repair / ("assisted" if use_model else "ordinary")
    before, after = directory / "base", directory / "candidate"
    before.mkdir(parents=True)
    after.mkdir()
    old = check(repair, source, before)
    candidate, plan = review.propose(repair, source, revision=revision, source_digest=old["artifact_sha256"],
                                     evidence_ref=old["receipt"], use_model=use_model)
    save(directory / "proposal.json", plan)
    new = check(repair, candidate, after)
    reports = {r["build"]: r for r in (old, new)}
    # Evidence is exclusively from the two runs above, not proposal flags or supplied files.
    verdict = review.compare(plan, git("show", revision + ":" + spec.path), candidate,
                             revision=revision, read_evidence=reports.get)
    return dict(kind=spec.kind, mode=directory.name, model=plan["model"], outcome=verdict,
                base=old["build"], candidate=new["build"], revision=revision,
                before_failed=len(old["failures"]), after_failed=len(new["failures"]),
                tests=len(new["tests"]), proposal_seconds=plan["elapsed_seconds"],
                check_seconds=round(old["elapsed_seconds"] + new["elapsed_seconds"], 6),
                changed_lines=sum(line.startswith(("+", "-")) for line in plan["diff"].splitlines()[2:]),
                receipt=str(directory.relative_to(root)), tokens=None, cost=None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new private evidence directory")
    parser.add_argument("--model", action="store_true", help="also try the governed loopback selector")
    args = parser.parse_args()
    args.output.mkdir(parents=True, mode=0o700, exist_ok=False)
    runs = []
    settings = load_llm_settings() if args.model else None
    for recipe in CASES:
        for mode in ([False, True] if args.model else [False]):
            row = trial(recipe, args.output, mode)
            print(json.dumps(row), flush=True)
            runs.append(row)
            save(args.output / "summary.json", dict(
                verifier_revision=git("rev-parse", "HEAD").decode().strip(),
                verifier_sha256=review.digest(Path(__file__).read_bytes()),
                reviewer_sha256=review.digest(Path(review.__file__).read_bytes()),
                model=Path(settings.model).name if settings and settings.model else None, runs=runs))
    if not all(r["outcome"] == "cleared_in_test_scope" for r in runs):
        sys.exit(1)
