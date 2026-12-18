#!/usr/bin/env python3
"""The community suite path is built and run from public code only.

Checks, statically (no network, no Docker), that:

* every domain suite (agentic_os/suites.py) composes only apps that live in this repository's apps/ and are not excluded
  from the community suite (EXCLUDED_APPS: an app whose engine is not public);
* every module the suite image imports from those apps (their non-test, non-seed Python files) is the standard library,
  an app of this repository, or a distribution on PUBLIC_MODULES;
* the kernel dependencies the image installs (pyproject.toml `dependencies`) fetch code only from PUBLIC_GIT_REPOS;
* Dockerfile.suite, read instruction by instruction (continuations joined, heredoc bodies attached), uses only the
  instructions it needs; its base is exactly the pinned base of Dockerfile; COPY --from names only its own stages; RUN
  mounts only caches; nothing downloads (no URL, curl, wget, ADD); and pip installs only the checkout, without extras, and
  the packages on PIP_EXTRA_PACKAGES;
* with --deploy: every image deploy/apps/*.yml runs is on the image allowlist (a first-party public image named exactly,
  or a third-party core pinned by digest from PUBLIC_IMAGE_PREFIXES); every build context is a local path; and no file
  under deploy/apps (any name, any case) asks for a registry login or names a first-party image or repository that is
  not public.

It is an allowlist: anything not named here fails, so a new dependency is a reviewed change to this file. It is a static
check of the files as written; it does not replace review, and the release workflow also scans the built layers.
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

#: the PyPI packages Dockerfile.suite may install besides the checkout itself (by name; extras of these are allowed)
PIP_EXTRA_PACKAGES = {"uvicorn"}

#: the Dockerfile instructions Dockerfile.suite may use (no ADD: it downloads; no ONBUILD: it hides work in another build)
DOCKERFILE_INSTRUCTIONS = {"FROM", "WORKDIR", "ARG", "COPY", "RUN", "ENV", "LABEL", "USER", "EXPOSE", "HEALTHCHECK", "CMD"}

#: third-party cores and their databases: public images, each pinned by an immutable digest.
PUBLIC_IMAGE_PREFIXES = (
    "twentycrm/twenty@", "frappe/erpnext@", "mariadb@", "postgres@", "pgvector/pgvector@", "redis@", "chatwoot/chatwoot@",
    "getlago/api@", "getlago/front@", "getlago/postgres-partman@", "listmonk/listmonk@", "metabase/metabase@",
    "ghcr.io/gitroomhq/postiz-app@", "ghcr.io/umami-software/umami@", "ghcr.io/dgtlmoon/changedetection.io@",
    "onlyoffice/documentserver@", "crowdsecurity/crowdsec@",
    "nginx@",                     # compose.metabase-theme.yml: the theme proxy in front of Metabase
)

#: placeholders the deploy documentation may write instead of one suite's image name
IMAGE_NAME_PLACEHOLDERS = {"rails-suite-<suite>", "rails-suite-*"}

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


def first_party_image_names() -> set[str]:
    """The first-party images that are public: Projects and one suite image per domain suite, named exactly."""
    return {"redevops-projects"} | {f"rails-suite-{name}" for name in _suites()}


def _first_party_image(ref: str) -> bool:
    m = re.fullmatch(r"(?:\$\{SUITE_REGISTRY:-ghcr\.io/redevops-io\}|ghcr\.io/redevops-io)/([a-z0-9-]+)"
                     r"(?::[A-Za-z0-9_.${}:-]+|@sha256:[0-9a-f]{64})?", ref)
    return bool(m) and m.group(1) in first_party_image_names()


def _dynamic_import_literal(node) -> str | None:
    """The module named by importlib.import_module("x") / import_module("x") / __import__("x"), when it is a literal."""
    if not isinstance(node, ast.Call) or not node.args:
        return None
    f = node.func
    name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
    if name not in ("import_module", "__import__"):
        return None
    arg = node.args[0]
    return arg.value if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else None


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
                elif (lit := _dynamic_import_literal(node)) is not None:
                    mods = [lit]
                for m in mods:
                    top = m.split(".")[0]
                    if top not in allowed:
                        errors.append(f"{py.relative_to(ROOT)}:{node.lineno}: imports {m!r}, which is not on the public allowlist")
    return errors


def _fetch_source(token: str) -> str | None:
    """The public repository a requirement's URL names, or None when it is anything else (another repository, git://, hg+, svn+,
    http, file, ssh). Only `git+https://<public repo>.git[@ref]` is accepted."""
    m = re.fullmatch(r"git\+(https://github\.com/redevops-io/[A-Za-z0-9_.-]+?\.git)(?:@[\w.+-]+)?", token)
    return m.group(1) if m and m.group(1) in PUBLIC_GIT_REPOS else None


def check_kernel_dependencies() -> list[str]:
    """What `pip install .` fetches: the project's dependencies AND the build requirements of [build-system] (pip installs those
    first, in an isolated environment). Any URL in them must be a public repository of PUBLIC_GIT_REPOS."""
    import tomllib  # noqa: PLC0415
    doc = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    groups = {"dependency": doc.get("project", {}).get("dependencies", []),
              "build requirement": doc.get("build-system", {}).get("requires", [])}
    errors = []
    for kind, reqs in groups.items():
        for d in reqs:
            for token in re.findall(r"[^\s;]*://[^\s;]*|git@[^\s;]+", d):
                if _fetch_source(token) is None:
                    errors.append(f"pyproject.toml: {kind} {d!r} fetches from {token}, which is not on the public repository allowlist")
    return errors


def _instructions(text: str) -> list[tuple[str, str]]:
    """Dockerfile.suite as (INSTRUCTION, rest) pairs: comment lines dropped, `\\` continuations joined, heredoc bodies attached."""
    lines, out, i = text.splitlines(), [], 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        buf = line
        while buf.rstrip().endswith("\\") and i < len(lines):
            nxt = lines[i]
            i += 1
            if not nxt.strip() or nxt.lstrip().startswith("#"):
                continue        # Docker skips blank and comment lines inside a continuation and keeps joining
            buf = buf.rstrip()[:-1] + " " + nxt.strip()
        for tag in re.findall(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?", buf):
            body = []
            while i < len(lines) and lines[i].strip() != tag:
                body.append(lines[i])
                i += 1
            i += 1
            buf += "\n" + "\n".join(body)
        kw, _, rest = buf.strip().partition(" ")
        out.append((kw.upper(), rest.strip()))
    return out


def _flags(rest: str) -> tuple[list[str], str]:
    flags, words = [], rest.split(" ")
    while words and words[0].startswith("--"):
        flags.append(words.pop(0))
    return flags, " ".join(words)


_URL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://|git@|\bgithub\.com[:/]")
_FETCH = re.compile(r"(?i)\b(curl|wget|aria2c|scp|rsync|git\s+(clone|fetch|pull|archive)|urlopen|urllib|http\.client|requests\.get|socket)\b")
_PIP_OPTIONS = {"--no-cache-dir", "-q", "--quiet"}


def _pip_installs(body: str) -> list[str]:
    """Every argument of every `pip install` in a RUN body."""
    args = []
    for m in re.finditer(r"\bpip3?\s+install\s+(.*?)(?=&&|\|\||;|\n|$)", body):
        args += [a.strip("'\"") for a in m.group(1).split()]
    return args


def check_dockerfile() -> list[str]:
    text = (ROOT / "Dockerfile.suite").read_text(encoding="utf-8")
    pinned = re.search(r"^FROM\s+(python:\S+@sha256:[0-9a-f]{64})", (ROOT / "Dockerfile").read_text(encoding="utf-8"), re.M)
    errors, stages = [], set()
    # A parser directive (# syntax=<image>) makes BuildKit pull and run that image as the build frontend, before any check here
    # applies: refused, whatever its image (the default frontend of the builder is used).
    for m in re.finditer(r"(?im)^[ \t]*#[ \t]*(syntax|escape|check)[ \t]*=.*$", text):
        errors.append(f"Dockerfile.suite: parser directive {m.group(0).strip()!r} is not allowed (it chooses the build frontend or parser)")
    if "docker login" in text.lower():
        errors.append("Dockerfile.suite: contains 'docker login'")
    for kw, rest in _instructions(text):
        where = f"Dockerfile.suite: {kw} {rest.splitlines()[0][:80]}"
        if kw not in DOCKERFILE_INSTRUCTIONS:
            errors.append(f"{where}: the instruction {kw} is not allowed (ADD downloads; only {sorted(DOCKERFILE_INSTRUCTIONS)})")
            continue
        flags, args = _flags(rest)
        if kw == "FROM":
            words = args.split()
            if flags:
                errors.append(f"{where}: FROM takes no flags here")
            if words and words[0] not in stages and (not pinned or words[0] != pinned.group(1)):
                errors.append(f"{where}: base image {words[0]} is not a stage of this file nor the pinned public base of Dockerfile")
            if len(words) == 3 and words[1].upper() == "AS":
                stages.add(words[2])
        elif kw == "COPY":
            for f in flags:
                if f.startswith("--from="):
                    if f.split("=", 1)[1] not in stages:
                        errors.append(f"{where}: copies from {f.split('=', 1)[1]}, which is not a stage of this file")
                elif f.split("=", 1)[0] not in ("--chown", "--chmod", "--link"):
                    errors.append(f"{where}: the flag {f} is not allowed")
        elif kw == "RUN":
            for f in flags:
                if not (f.startswith("--mount=") and "type=cache" in f and "from=" not in f):
                    errors.append(f"{where}: the flag {f} is not allowed (RUN may mount only a cache, from no image)")
            if _FETCH.search(args):
                errors.append(f"{where}: downloads ({_FETCH.search(args).group(0)}); the image is built from the checkout and pyproject.toml only")
            for a in _pip_installs(args):
                if a.startswith("-"):
                    if a not in _PIP_OPTIONS:
                        errors.append(f"{where}: pip option {a} is not allowed")
                elif a != ".":
                    name = re.match(r"[A-Za-z0-9_.-]+", a)
                    if not name or name.group(0) in (".", "") or name.group(0).lower() not in PIP_EXTRA_PACKAGES:
                        errors.append(f"{where}: pip installs {a!r}; only the checkout (`.`, no extras) and {sorted(PIP_EXTRA_PACKAGES)}")
        if kw == "HEALTHCHECK":
            for url in re.findall(r"(?i)[a-z][a-z0-9+.-]*://[^'\"\s]*", rest):
                if not url.startswith("http://127.0.0.1"):
                    errors.append(f"{where}: the health check calls {url}; only 127.0.0.1")
        elif _URL.search(rest):
            errors.append(f"{where}: names a URL or remote repository ({_URL.search(rest).group(0)}); nothing is fetched by the image build")
    return errors


def compose_images(path: Path) -> list[str]:
    return [str(s["image"]) for s in _compose_services(path) if s.get("image")]


def _compose_services(path: Path) -> list[dict]:
    """Compose's own tags (!reset, !override) only change merging; they are read as plain values."""
    return [s for s in (_compose_doc(path).get("services") or {}).values() if isinstance(s, dict)]


_LOGIN = re.compile(r"(?i)\b(docker|podman|nerdctl|oras|helm\s+registry)\s+login\b")
_FIRST_PARTY_REF = re.compile(r"(?i)ghcr\.io/redevops-io\}?/([^\s\"'`),;\]}|]*)")
_REPO_REF = re.compile(r"(?i)(?:github\.com|githubusercontent\.com)[:/]redevops-io/([A-Za-z0-9_.-]+)")


def _compose_doc(path: Path) -> dict:
    import yaml  # noqa: PLC0415

    class _Loader(yaml.SafeLoader):
        pass
    _Loader.add_multi_constructor("!", lambda loader, suffix, node: loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode)
                                  else loader.construct_mapping(node) if isinstance(node, yaml.MappingNode) else loader.construct_scalar(node))
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader) or {}  # noqa: S506 - a SafeLoader subclass


def _compose_structure(f: Path, deploy: Path) -> list[str]:
    """Compose features that bring in other files, images or build inputs than the ones checked here: refused."""
    rel, doc, errors = f.relative_to(ROOT), _compose_doc(f), []
    if "include" in doc:
        errors.append(f"{rel}: top-level include: brings in compose files this check does not read")
    for name, svc in (doc.get("services") or {}).items():
        if not isinstance(svc, dict):
            continue
        ext = svc.get("extends")
        if isinstance(ext, dict) and ext.get("file"):
            target = (f.parent / str(ext["file"])).resolve()
            if target.parent != deploy.resolve() or target.suffix not in (".yml", ".yaml"):
                errors.append(f"{rel}: service {name} extends {ext['file']}, which is not a compose file of deploy/apps")
        build = svc.get("build")
        if isinstance(build, dict):
            for key in ("additional_contexts", "dockerfile_inline", "ssh", "secrets"):
                if key in build:
                    errors.append(f"{rel}: service {name} build.{key} is not allowed")
            if build.get("dockerfile") not in (None, "Dockerfile.suite"):
                errors.append(f"{rel}: service {name} builds {build['dockerfile']}; the suite images are built from Dockerfile.suite only")
        context = str((build.get("context") if isinstance(build, dict) else build) or "") if build else ""
        if context and not _URL.search(context) and not context.startswith("/"):
            target = (f.parent / context).resolve()
            if target != ROOT.resolve() and ROOT.resolve() not in target.parents:
                errors.append(f"{rel}: service {name} builds from {context}, outside this repository")
    return errors


def check_deploy() -> list[str]:
    errors = []
    deploy = ROOT / "deploy" / "apps"
    allowed = first_party_image_names() | IMAGE_NAME_PLACEHOLDERS
    for f in sorted([*deploy.glob("*.yml"), *deploy.glob("*.yaml")]):
        errors += _compose_structure(f, deploy)
        for svc in _compose_services(f):
            image = str(svc.get("image") or "")
            if image and not _first_party_image(image) and not (image.startswith(PUBLIC_IMAGE_PREFIXES) and re.search(r"@sha256:[0-9a-f]{64}$", image)):
                errors.append(f"{f.relative_to(ROOT)}: image {image} is neither a public first-party image nor a digest-pinned public core")
            build = svc.get("build")
            context = str((build.get("context") if isinstance(build, dict) else build) or "") if build else ""
            if build and (not context or _URL.search(context) or context.startswith("/")):
                errors.append(f"{f.relative_to(ROOT)}: builds from {context!r}; a build context is a relative path in this repository")
    for p in sorted(deploy.rglob("*")):
        if p.is_symlink():
            errors.append(f"{p.relative_to(ROOT)}: a symbolic link under deploy/apps (its target is not checked)")
    for f in sorted(p for p in deploy.rglob("*") if p.is_file() and not p.is_symlink()):
        if ".suite" in f.parts or "__pycache__" in f.parts:
            continue
        raw = f.read_bytes()
        if b"\0" in raw[:4096]:
            continue
        text = raw.decode("utf-8", errors="replace")
        rel = f.relative_to(ROOT)
        if _LOGIN.search(text):
            errors.append(f"{rel}: asks for a registry login; the community suite pulls public images only")
        for m in _FIRST_PARTY_REF.finditer(text):
            name = re.split(r"[:@]", m.group(1))[0].rstrip(".")
            if name not in allowed:
                errors.append(f"{rel}: names ghcr.io/redevops-io/{m.group(1)}, which is not a public suite image")
        for m in _REPO_REF.finditer(text):
            if m.group(1).removesuffix(".git") not in PUBLIC_REPO_NAMES:
                errors.append(f"{rel}: names the repository redevops-io/{m.group(1)}, which is not on the public list")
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
