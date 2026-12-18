#!/usr/bin/env python3
"""The community suite path is built and run from public code only.

Checks, statically (no network, no Docker), that:

* every domain suite (agentic_os/suites.py) composes only apps that live in this repository's apps/ and are not excluded
  from the community suite (EXCLUDED_APPS: an app whose engine is not public);
* every module the suite image imports from those apps (their non-test, non-seed Python files) is the standard library,
  an app of this repository, or a distribution on PUBLIC_MODULES;
* the kernel dependencies the image installs (pyproject.toml `dependencies`) fetch code only from PUBLIC_GIT_REPOS;
* Dockerfile.suite copies nothing but this repository and pulls only its pinned public base image;
* with --deploy: every image deploy/apps/*.yml runs is on the image allowlist (the two first-party public images, or a
  third-party core pinned by digest from PUBLIC_IMAGE_PREFIXES), and nothing in deploy/apps asks for a registry login.

It is an allowlist: anything not named here fails, so a new dependency is a reviewed change to this file.
Run: python3 scripts/check_suite_public.py [--suite NAME] [--deploy]
"""
from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APPS = ROOT / "apps"

#: apps that exist in apps/ but are not part of the community suite (owner decision 2026-12-18: video-ad imports a video engine that is not public).
EXCLUDED_APPS = {"video-ad"}

#: top-level modules the suite apps may import besides the standard library and the apps themselves (all public distributions).
PUBLIC_MODULES = {
    "agentic_os",                 # this repository (the kernel, installed from the checkout)
    "runtime_contracts", "discovery_runtime", "knowledge_frontier",   # public git dependencies of the kernel
    "context_runtime",            # public (redevops-io/context-runtime); only optional app code paths import it
    "fastapi", "starlette", "uvicorn", "httpx", "yaml", "pydantic", "cryptography",
    "boto3", "pymysql",           # optional, imported lazily by agentic-privacy (S3 export) and edge-sentinel (Doris)
}

#: the only repositories the image may fetch code from (all public).
PUBLIC_GIT_REPOS = {
    "https://github.com/redevops-io/runtime-contracts.git",
    "https://github.com/redevops-io/discovery-runtime.git",
    "https://github.com/redevops-io/knowledge-frontier.git",
}

#: the repositories the deploy files may name (this one and the public git dependencies)
PUBLIC_REPO_NAMES = {"agentic-os"} | {u.rsplit("/", 1)[1].removesuffix(".git") for u in PUBLIC_GIT_REPOS}

#: first-party images the suite compose may run (both public; the suite images are published by oci-suite-release.yml).
FIRST_PARTY_IMAGES = re.compile(r"^(\$\{SUITE_REGISTRY:-ghcr\.io/redevops-io\}|ghcr\.io/redevops-io)/(redevops-projects|rails-suite-[a-z-]+)([:@].*)?$")

#: third-party cores and their databases: public images, each pinned by an immutable digest.
PUBLIC_IMAGE_PREFIXES = (
    "twentycrm/twenty@", "frappe/erpnext@", "mariadb@", "postgres@", "pgvector/pgvector@", "redis@", "chatwoot/chatwoot@",
    "getlago/api@", "getlago/front@", "getlago/postgres-partman@", "listmonk/listmonk@", "metabase/metabase@",
    "ghcr.io/gitroomhq/postiz-app@", "ghcr.io/umami-software/umami@", "ghcr.io/dgtlmoon/changedetection.io@",
    "onlyoffice/documentserver@", "crowdsecurity/crowdsec@",
    "nginx@",                     # compose.metabase-theme.yml: the theme proxy in front of Metabase
)

_SKIP_FILE = re.compile(r"^(test_.*|conftest|seed|seed_.*)\.py$")


class _Suite:
    def __init__(self, name: str, apps: tuple):
        self.name, self.apps = name, apps


def _suites() -> dict:
    """The domain suites as declared in agentic_os/suites.py, read without importing the kernel (this check runs before anything is installed)."""
    tree = ast.parse((ROOT / "agentic_os" / "suites.py").read_text(encoding="utf-8"))
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and getattr(node.value.func, "id", "") == "Suite":
            kw = {k.arg: k.value for k in node.value.keywords}
            name = ast.literal_eval(kw["name"])
            out[name] = _Suite(name, tuple(ast.literal_eval(kw["apps"])))
    if not out:
        raise SystemExit("no Suite(...) declarations found in agentic_os/suites.py")
    return out


def check_suite(name: str, suite) -> list[str]:
    errors: list[str] = []
    local = {p.name for p in APPS.iterdir() if p.is_dir()}
    for app in suite.apps:
        if app in EXCLUDED_APPS:
            errors.append(f"suite {name}: composes {app}, which is excluded from the community suite")
        if app not in local:
            errors.append(f"suite {name}: composes {app}, which is not an app of this repository")
    allowed = set(sys.stdlib_module_names) | PUBLIC_MODULES | {a.replace("-", "_") for a in local} | local
    for app in (*suite.apps, "_suite-server"):
        for py in sorted((APPS / app).rglob("*.py")):
            if _SKIP_FILE.match(py.name) or "__pycache__" in py.parts:
                continue
            try:
                tree = ast.parse(py.read_text(encoding="utf-8"))
            except SyntaxError as e:
                errors.append(f"{py.relative_to(ROOT)}: does not parse ({e.msg})")
                continue
            for node in ast.walk(tree):
                mods: list[str] = []
                if isinstance(node, ast.Import):
                    mods = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                    mods = [node.module]
                for m in mods:
                    top = m.split(".")[0]
                    if top not in allowed:
                        errors.append(f"{py.relative_to(ROOT)}:{node.lineno}: imports {m!r}, which is not on the public allowlist")
    return errors


def check_kernel_dependencies() -> list[str]:
    import tomllib  # noqa: PLC0415
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]
    errors = []
    for d in deps:
        for url in re.findall(r"(?:git\+)?(https?://\S+?|ssh://\S+?|git@\S+?)(?:@v?[\w.]+)?(?:\s|;|$)", d):
            base = url.split("@")[0] if url.startswith("https://") and url.count("@") else url
            if base not in PUBLIC_GIT_REPOS:
                errors.append(f"pyproject.toml: dependency {d!r} fetches from {base}, which is not on the public repository allowlist")
    return errors


def check_dockerfile() -> list[str]:
    text = (ROOT / "Dockerfile.suite").read_text(encoding="utf-8")
    errors = []
    for m in re.finditer(r"^FROM\s+(\S+)", text, re.M):
        ref = m.group(1)
        if ref in ("kernel", "select"):
            continue
        if not re.fullmatch(r"python:3\.12-slim@sha256:[0-9a-f]{64}", ref):
            errors.append(f"Dockerfile.suite: base image {ref} is not the pinned public python image")
    for bad in ("git+ssh", "git@", "docker login", "--mount=type=secret", "ADD http"):
        if bad in text:
            errors.append(f"Dockerfile.suite: contains {bad!r}")
    for m in re.finditer(r"pip install[^\n]*", text):
        for url in re.findall(r"https?://\S+", m.group(0)):
            errors.append(f"Dockerfile.suite: installs from a URL ({url}); install from the checkout and pyproject.toml only")
    return errors


def compose_images(path: Path) -> list[str]:
    import yaml  # noqa: PLC0415

    class _Loader(yaml.SafeLoader):     # Compose's own tags (!reset, !override) only change merging; read them as plain values
        pass
    _Loader.add_multi_constructor("!", lambda loader, suffix, node: loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode)
                                  else loader.construct_mapping(node) if isinstance(node, yaml.MappingNode) else loader.construct_scalar(node))
    doc = yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader) or {}  # noqa: S506 - a SafeLoader subclass
    return [str(s["image"]) for s in (doc.get("services") or {}).values() if isinstance(s, dict) and s.get("image")]


def check_deploy() -> list[str]:
    errors = []
    deploy = ROOT / "deploy" / "apps"
    for f in sorted(deploy.glob("*.yml")):
        for image in compose_images(f):
            if FIRST_PARTY_IMAGES.match(image):
                continue
            if image.startswith(PUBLIC_IMAGE_PREFIXES) and re.search(r"@sha256:[0-9a-f]{64}$", image):
                continue
            errors.append(f"{f.relative_to(ROOT)}: image {image} is neither a public first-party image nor a digest-pinned public core")
    for f in sorted(p for p in deploy.rglob("*") if p.is_file() and p.suffix in (".yml", ".yaml", ".sh", ".py", ".md", ".example", ".ps1")):
        if ".suite" in f.parts:
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        if re.search(r"docker\s+login", text):
            errors.append(f"{f.relative_to(ROOT)}: asks for a registry login; the community suite pulls public images only")
        for m in re.finditer(r"ghcr\.io/redevops-io/([A-Za-z0-9_.-]+)", text):
            if not re.fullmatch(r"redevops-projects|rails-suite-[a-z-]*", m.group(1)):
                errors.append(f"{f.relative_to(ROOT)}: names ghcr.io/redevops-io/{m.group(1)}, which is not a public suite image")
        for m in re.finditer(r"github\.com/redevops-io/([A-Za-z0-9_.-]+)", text):
            if m.group(1).removesuffix(".git") not in PUBLIC_REPO_NAMES:
                errors.append(f"{f.relative_to(ROOT)}: names the repository redevops-io/{m.group(1)}, which is not on the public list")
    return errors


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--suite", help="check one suite (default: all)")
    ap.add_argument("--deploy", action="store_true", help="also check deploy/apps (the community compose)")
    a = ap.parse_args(argv)
    suites = _suites()
    if a.suite and a.suite not in suites:
        print(f"unknown suite {a.suite!r}; one of {sorted(suites)}", file=sys.stderr)
        return 2
    errors: list[str] = []
    for name in ([a.suite] if a.suite else sorted(suites)):
        errors += check_suite(name, suites[name])
    errors += check_kernel_dependencies() + check_dockerfile()
    if a.deploy:
        errors += check_deploy()
    for e in errors:
        print(e, file=sys.stderr)
    print(f"suite public check: {'FAILED, ' + str(len(errors)) + ' finding(s)' if errors else 'ok'}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
