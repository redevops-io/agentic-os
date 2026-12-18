#!/usr/bin/env python3
"""The community suite path is built and run from public code only.

Checks, statically (no network, no Docker), that:

* every domain suite (agentic_os/suites.py) composes only apps that live in this repository's apps/ and are not excluded
  from the community suite (EXCLUDED_APPS: an app whose engine is not public);
* every module the suite image imports from those apps (their non-test, non-seed Python files) is the standard library,
  an app of this repository, or a distribution on PUBLIC_MODULES;
* the kernel dependencies the image installs (pyproject.toml `dependencies`) fetch code only from PUBLIC_GIT_REPOS;
* Dockerfile.suite holds only printable ASCII, space and newline, and is read instruction by instruction the way Docker
  reads it (lines split on \n only, continuations joined with nothing inserted, a heredoc only on the one RUN that is
  exactly `python - <<'TAG'`). It uses only the instructions it needs; its base is exactly the pinned base of Dockerfile;
  COPY --from names only its own stages; every RUN is a chain of allowlisted commands (_RUN_SEGMENTS, and pip installing
  only the checkout, without extras, and PIP_EXTRA_PACKAGES); the heredoc body is one of HEREDOC_SHA256; every COPY is on
  DOCKERFILE_COPY and WORKDIR is /app; ENV sets only DOCKERFILE_ENV's exact values, after the last pip install, and ARG
  only DOCKERFILE_ARGS (never PIP_* or UV_*); nothing names a URL or a download. Runtime commands (CMD, ENTRYPOINT, the
  HEALTHCHECK command) are not checked beyond their URLs;
* with --deploy: every image deploy/apps/*.yml runs is on the image allowlist (a first-party public image named exactly,
  or a third-party core pinned by digest from PUBLIC_IMAGE_PREFIXES); every build is Dockerfile.suite from the repository
  root with at most the SUITE argument, or deploy/egress (its Dockerfile checked, base pinned by digest); compose files use
  only allowlisted top-level and service keys (no include, models, configs, secrets or provider); and no file under
  deploy/apps (any name, any case) asks for a registry login or
  names a first-party image or repository that is not public. CI runs it with --deploy (suite-public-check.yml).

It is an allowlist: anything not named here fails, so a new dependency is a reviewed change to this file. It is a static
check of the files as written; it does not replace review, and the release workflow also scans the built layers.
Run: python3 scripts/check_suite_public.py [--suite NAME] [--deploy]
"""
from __future__ import annotations

import argparse
import ast
import hashlib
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
            tokens = set(re.findall(r"[^\s;]*://[^\s;]*|git@[^\s;]+", d))
            direct = re.match(r"\s*[A-Za-z0-9_.\[\], -]+?\s*@\s*([^\s;]+)", d)     # PEP 508 `name @ <url>`, any scheme (file:/x too)
            if direct:
                tokens.add(direct.group(1))
            for token in sorted(tokens):
                if _fetch_source(token) is None:
                    errors.append(f"pyproject.toml: {kind} {d!r} fetches from {token}, which is not on the public repository allowlist")
    return errors


def _characters(text: str, name: str = "Dockerfile.suite") -> list[str]:
    """Only printable ASCII, space and \\n. Docker splits lines on \\n only, while Python's splitlines() also splits on \\r, \\v, \\f,
    \\x1c-\\x1e, NEL, U+2028 and U+2029, and str.strip() removes Unicode spaces such as NBSP: any of them could make this check
    and Docker read different instructions (a hidden directive or RUN). Tabs are refused too (`<<-` strips them)."""
    errors = []
    for n, line in enumerate(text.split("\n"), 1):
        for col, ch in enumerate(line, 1):
            if not " " <= ch <= "~":
                errors.append(f"{name}:{n}:{col}: the character {ch!r} (U+{ord(ch):04X}) is not allowed; only printable ASCII, space and newline")
                if len(errors) >= 20:
                    return errors + [f"{name}: more characters that are not allowed (not listed)"]
    return errors


#: the one heredoc form Dockerfile.suite may use: a RUN that is exactly `python - <<'TAG'` (quoted: no expansion in the body)
_HEREDOC_RUN = re.compile(r"python - <<'([A-Z][A-Z0-9_]*)'")
_CONTINUATION = re.compile(r"\\[ ]*$")


def _instructions(text: str, name: str = "Dockerfile.suite") -> tuple[list[tuple[str, str, str | None]], list[str]]:
    """Dockerfile.suite as (INSTRUCTION, rest, heredoc body or None), read the way Docker reads it: lines split on \\n only, comment
    lines dropped, a `\\` continuation joined to the next line with nothing inserted. A heredoc is read only on RUN, and only in
    the form of _HEREDOC_RUN; `<<` anywhere else is refused (Docker reads heredocs on RUN, COPY and ADD, so a marker on another
    instruction would make this check and Docker disagree on where the next instruction starts). A blank or comment line inside a
    continuation is refused: Docker's handling of it has changed between versions."""
    lines, out, errors, i = text.split("\n"), [], [], 0
    while i < len(lines):
        line = lines[i]
        start = i + 1
        i += 1
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        buf = line
        while _CONTINUATION.search(buf):
            if i >= len(lines):
                errors.append(f"{name}:{start}: a continuation at the end of the file")
                break
            nxt = lines[i]
            i += 1
            if not nxt.strip() or nxt.lstrip().startswith("#"):
                errors.append(f"{name}:{i}: a blank or comment line inside a continuation is not allowed")
                continue
            buf = _CONTINUATION.sub("", buf) + nxt
        kw, _, rest = buf.strip().partition(" ")
        kw, rest, body = kw.upper(), rest.strip(), None
        if "<<" in rest:
            m = _HEREDOC_RUN.fullmatch(rest) if kw == "RUN" else None
            if not m:
                errors.append(f"{name}:{start}: `<<` in {kw} is not allowed; the only heredoc is a RUN that is exactly "
                              f"`python - <<'TAG'`")
            else:
                tag, collected = m.group(1), []
                while i < len(lines) and lines[i] != tag:
                    collected.append(lines[i])
                    i += 1
                if i >= len(lines):
                    errors.append(f"{name}:{start}: the heredoc {tag} has no end line")
                i += 1
                body = "\n".join(collected)
        out.append((kw, rest, body))
    return out, errors


#: the commands a RUN may chain with `&&` (each segment must match one of these in full, spaces collapsed). An allowlist: a RUN
#: cannot download through a spelling a denylist misses (import_module('url'+'lib'), a split word, $(...), a pipe).
_RUN_SEGMENTS = tuple(re.compile(p) for p in (
    r"apt-get update",
    r"apt-get install -y --no-install-recommends git",        # only to resolve the public git-pinned kernel dependencies
    r"apt-get purge -y git",
    r"apt-get autoremove -y",
    r"rm -rf(?: (?:/var/lib/apt/lists/\*|/var/log/apt|/var/log/dpkg\.log|/var/log/alternatives\.log|/var/cache/ldconfig/aux-cache))+",
    r"groupadd --system --gid [0-9]+ [a-z][a-z0-9-]*",
    r"useradd --system --uid [0-9]+ --gid [0-9]+ --create-home --shell /usr/sbin/nologin [a-z][a-z0-9-]*",
    r"mkdir -p /data",
    r"chown [a-z][a-z0-9-]*:[a-z][a-z0-9-]* /data",
))
#: `pip install` with these inline settings only (literal values); its arguments are checked by _pip_argument
_PIP_SEGMENT = re.compile(r"((?:(?:AGENTIC_OS_SKIP_UI_FETCH|PIP_NO_CACHE_DIR)=1 )*)pip install((?: \S+)+)")


def _pip_argument(a: str) -> str | None:
    """Why a `pip install` argument is refused, or None: an option of _PIP_OPTIONS, the checkout `.` (no extras), or a package of
    PIP_EXTRA_PACKAGES with optional extras and a `>=` lower bound (double-quoted when it has `[` or `>`, as the shell needs)."""
    if a.startswith("-"):
        return None if a in _PIP_OPTIONS else f"pip option {a} is not allowed"
    if a == ".":
        return None
    m = re.fullmatch(r'"([A-Za-z0-9_.-]+)(\[[a-z0-9,-]+\])?(>=[0-9][0-9.]*)?"|([A-Za-z0-9_-]+)', a)
    name = m and (m.group(1) or m.group(4))
    if not name or name.lower() not in PIP_EXTRA_PACKAGES:
        return f"pip installs {a!r}; only the checkout (`.`, no extras) and {sorted(PIP_EXTRA_PACKAGES)}"
    return None


def _run_errors(where: str, args: str) -> list[str]:
    errors = []
    for seg in re.split(r" *&& *", args.strip()):
        seg = re.sub(r" +", " ", seg).strip()      # only spaces can be left: the character check refuses tabs and other whitespace
        if any(p.fullmatch(seg) for p in _RUN_SEGMENTS):
            continue
        m = _PIP_SEGMENT.fullmatch(seg)
        if m:
            errors += [f"{where}: {why}" for a in m.group(2).split() if (why := _pip_argument(a))]
            continue
        errors.append(f"{where}: the command {seg[:80]!r} is not on the RUN allowlist (no other command, operator, variable or substitution)")
    return errors


#: the heredoc RUN's Python, pinned by the sha256 of its exact body (the lines between `python - <<'TAG'` and `TAG`, joined with
#: \n, UTF-8). Any other body is refused: Python can reach a shell or the network in too many ways for a static check of the code
#: to hold (a from-import, a module reached through a kernel package, a file written and then imported), so a changed body is a
#: reviewed change to this list, like the other allowlists here.
HEREDOC_SHA256 = {
    # Dockerfile.suite, stage `select`: copies apps/_suite-server and the chosen suite's apps (agentic_os.suites.DOMAIN_SUITES)
    # from /src/apps to /out/apps, without tests, seeds, Dockerfiles, .env files or results; writes /out/apps/SUITE.
    "436fd064156e2a74ff44acc63fdb8ad747cbb362e073e9aecaaa46e9978484e8",
}


def _heredoc_errors(where: str, body: str) -> list[str]:
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    if digest in HEREDOC_SHA256:
        return []
    return [f"{where}: the heredoc body (sha256 {digest}) is not a reviewed body listed in HEREDOC_SHA256"]


#: the exact ENV settings Dockerfile.suite may make, name -> value. HOME and PYTHONPATH also choose where pip reads its
#: configuration and what Python imports first, so they are exact, and every ENV comes after every pip install (see check_dockerfile).
DOCKERFILE_ENV = {"AGENTIC_OS_PACKAGED": "1", "AGENTIC_OS_REQUIRE_PERMISSIONS_SETTING": "1", "AGENTIC_OS_CONTAINER": "1",
                  "PYTHONPATH": "/app/apps", "PORT": "8300", "HOST": "0.0.0.0", "SUITE": "${SUITE}", "HOME": "/home/app"}
DOCKERFILE_ARGS = {"SOURCE_DATE_EPOCH", "SUITE"}
#: the exact COPY instructions, destination -> (the --from stage or None, the sources allowed there)
DOCKERFILE_COPY = {
    "./": (None, {"pyproject.toml", "README.md", "modules.yaml", "hatch_build.py", "LICENSE", "LICENSE-COMMONS-CLAUSE", "LICENSE.md",
                  "LICENSING.md"}),
    "./agentic_os": (None, {"agentic_os"}),
    "./deploy/assets": (None, {"deploy/assets"}),
    "/src/apps": (None, {"apps"}),
    "/app/apps": ("select", {"/out/apps"}),
}


def _env_errors(where: str, kw: str, args: str) -> list[str]:
    errors = []
    words = args.split()
    if kw == "ENV" and words and "=" not in words[0]:
        return [f"{where}: write ENV as NAME=value (the legacy `ENV NAME value` form is not allowed)"]
    for w in words:
        name, eq, value = w.partition("=")
        if re.match(r"(?i)(PIP|UV)_", name):
            errors.append(f"{where}: {kw} {name} would choose where pip or uv installs from; not allowed")
        elif kw == "ENV" and DOCKERFILE_ENV.get(name) != value:
            errors.append(f"{where}: ENV {name}={value!r} is not on the allowlist (exact values: {DOCKERFILE_ENV})")
        elif kw == "ARG" and name not in DOCKERFILE_ARGS:
            errors.append(f"{where}: ARG {name!r} is not on the allowlist {sorted(DOCKERFILE_ARGS)}")
        elif kw == "ARG" and eq and not (re.fullmatch(r"[a-z0-9-]+", value) and (name != "SUITE" or value in _suites())):
            errors.append(f"{where}: ARG {name}={value!r}: a default is a literal suite name")
    return errors


def _flags(rest: str) -> tuple[list[str], str]:
    flags, words = [], rest.split(" ")
    while words and words[0].startswith("--"):
        flags.append(words.pop(0))
    return flags, " ".join(words)


_URL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://|git@|\bgithub\.com[:/]")
_FETCH = re.compile(r"(?i)\b(curl|wget|aria2c|scp|rsync|git\s+(clone|fetch|pull|archive)|urlopen|urllib|http\.client|requests\.get|socket)\b")
_PIP_OPTIONS = {"--no-cache-dir", "-q", "--quiet"}


def _raw_text(path: Path) -> str:
    """The file as Docker sees it: bytes decoded without newline translation (read_text() would turn \\r and \\r\\n into \\n
    before the character check sees them); undecodable bytes become U+FFFD, which the character check refuses."""
    return path.read_bytes().decode("utf-8", errors="replace")


def check_dockerfile() -> list[str]:
    text = _raw_text(ROOT / "Dockerfile.suite")
    pinned = re.search(r"^FROM\s+(python:\S+@sha256:[0-9a-f]{64})", (ROOT / "Dockerfile").read_text(encoding="utf-8"), re.M)
    errors, stages = [], set()
    # A parser directive (# syntax=<image>) makes BuildKit pull and run that image as the build frontend, before any check here
    # applies: refused, whatever its image (the default frontend of the builder is used).
    for m in re.finditer(r"(?im)^[ \t]*#[ \t]*(syntax|escape|check)[ \t]*=.*$", text):
        errors.append(f"Dockerfile.suite: parser directive {m.group(0).strip()!r} is not allowed (it chooses the build frontend or parser)")
    if "docker login" in text.lower():
        errors.append("Dockerfile.suite: contains 'docker login'")
    errors += _characters(text)
    instructions, parse_errors = _instructions(text)
    errors += parse_errors
    last_pip = max((n for n, (kw, rest, body) in enumerate(instructions) if kw == "RUN" and re.search(r"\bpip\b", rest)), default=-1)
    for n, (kw, rest, body) in enumerate(instructions):
        where = f"Dockerfile.suite: {kw} {rest[:80]}".rstrip()
        if kw not in DOCKERFILE_INSTRUCTIONS:
            errors.append(f"{where}: the instruction {kw} is not allowed (ADD downloads; only {sorted(DOCKERFILE_INSTRUCTIONS)})")
            continue
        if not rest:
            errors.append(f"{where}: {kw} without arguments")
            continue
        flags, args = _flags(rest)
        if kw in ("ENV", "ARG"):
            errors += _env_errors(where, kw, rest)
        if kw == "ENV" and n < last_pip:
            errors.append(f"{where}: ENV before a pip install would configure it; every ENV comes after the last pip install")
        if kw == "WORKDIR" and rest != "/app":
            errors.append(f"{where}: WORKDIR is /app only")
        if kw == "USER" and not re.fullmatch(r"[0-9]+:[0-9]+", rest):
            errors.append(f"{where}: USER is a numeric uid:gid")
        if kw == "EXPOSE" and not re.fullmatch(r"[0-9]+( [0-9]+)*", rest):
            errors.append(f"{where}: EXPOSE takes port numbers only")
        if body is not None:
            errors += _heredoc_errors(where, body)
            rest = rest + "\n" + body
        if kw == "FROM":
            words = args.split()
            if flags:
                errors.append(f"{where}: FROM takes no flags here")
            if words and words[0] not in stages and (not pinned or words[0] != pinned.group(1)):
                errors.append(f"{where}: base image {words[0]} is not a stage of this file nor the pinned public base of Dockerfile")
            if len(words) == 3 and words[1].upper() == "AS":
                stages.add(words[2])
        elif kw == "COPY":
            # exact sources and destinations: a COPY to /etc/pip.conf, ~/.config/pip, site-packages or a .pth file would configure
            # pip or Python without a single ENV
            words = args.split()
            stage = flags[0].split("=", 1)[1] if len(flags) == 1 and flags[0].startswith("--from=") else None
            allowed = DOCKERFILE_COPY.get(words[-1]) if len(words) >= 2 else None
            if (len(flags) > (stage is not None) or not allowed or allowed[0] != stage or not set(words[:-1]) <= allowed[1]
                    or (stage is not None and stage not in stages)):
                errors.append(f"{where}: not on the COPY allowlist (exact sources and destinations: DOCKERFILE_COPY)")
        elif kw == "RUN":
            for f in flags:
                errors.append(f"{where}: the flag {f} is not allowed (RUN takes no mount, network or security flag here)")
            if _FETCH.search(rest):
                errors.append(f"{where}: downloads ({_FETCH.search(rest).group(0)}); the image is built from the checkout and pyproject.toml only")
            if body is None:
                errors += _run_errors(where, args)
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


#: the top-level keys a compose file of deploy/apps may have (and `x-*` extension fields). Refused, among others: `include` (other
#: compose files), `models` (Docker Model Runner pulls an OCI artifact from any registry), `configs`/`secrets` (files from anywhere).
COMPOSE_TOP_KEYS = {"services", "volumes", "networks", "name"}
#: the keys a service may have. Refused, among others: `provider` (Compose runs a provider plugin binary on the host), `models`.
COMPOSE_SERVICE_KEYS = {"build", "cap_drop", "command", "depends_on", "entrypoint", "env_file", "environment", "extends", "extra_hosts",
                        "healthcheck", "image", "logging", "mem_limit", "networks", "ports", "profiles", "read_only", "restart",
                        "security_opt", "user", "volumes"}
#: top-level keys no YAML file under deploy/apps may have, compose file or not (any of them can be given to compose with -f)
_COMPOSE_INPUT_KEYS = {"include", "models", "configs", "secrets"}


def _compose_structure(f: Path, deploy: Path) -> list[str]:
    """Compose features that bring in other files, images, models, plugins or build inputs than the ones checked here: refused.
    A file is read as compose when it has `services` or its name starts with `compose`; every YAML file is checked for the keys
    of _COMPOSE_INPUT_KEYS."""
    rel, doc, errors = f.relative_to(ROOT), _compose_doc(f), []
    if not isinstance(doc, dict):
        return [f"{rel}: not a YAML mapping"]
    for key in sorted(set(map(str, doc)) & _COMPOSE_INPUT_KEYS):
        errors.append(f"{rel}: top-level {key}: brings in inputs this check does not read")
    if "services" in doc or f.name.lower().startswith("compose"):
        for key in sorted(map(str, doc)):
            if key not in COMPOSE_TOP_KEYS | _COMPOSE_INPUT_KEYS and not key.startswith("x-"):
                errors.append(f"{rel}: top-level {key} is not on the compose allowlist {sorted(COMPOSE_TOP_KEYS)}")
    for name, svc in (doc.get("services") or {}).items():
        if not isinstance(svc, dict):
            continue
        for key in sorted(set(map(str, svc)) - COMPOSE_SERVICE_KEYS):
            errors.append(f"{rel}: service {name} key {key} is not on the compose allowlist")
        ext = svc.get("extends")
        if isinstance(ext, dict) and ext.get("file"):
            target = (f.parent / str(ext["file"])).resolve()
            if target.parent != deploy.resolve() or target.suffix not in (".yml", ".yaml"):
                errors.append(f"{rel}: service {name} extends {ext['file']}, which is not a compose file of deploy/apps")
        if svc.get("build") is not None:
            errors += _compose_build(rel, f, name, svc["build"])
    return errors


#: the keys a compose `build:` may have. Anything else is refused: cache_from/cache_to (an imported cache can substitute
#: layers), additional_contexts, dockerfile_inline, ssh, secrets, network, extra_hosts, target, ...
COMPOSE_BUILD_KEYS = {"context", "dockerfile", "args"}
#: the two builds deploy/apps may run. A `dockerfile:` key names Dockerfile.suite, from the repository root, with at most the
#: build argument SUITE. Without one, the only context is deploy/egress (the optional egress overlay: compose.egress.yml), whose
#: own Dockerfile is checked by check_egress_dockerfile.
EGRESS_CONTEXT = "deploy/egress"


def _compose_build(rel, f: Path, name: str, build) -> list[str]:
    where = f"{rel}: service {name}"
    if isinstance(build, str):
        build = {"context": build}
    if not isinstance(build, dict):
        return [f"{where} build: {build!r} is neither a context nor a mapping"]
    errors = [f"{where} build.{k} is not allowed" + (" (an imported cache can substitute layers)" if k in ("cache_from", "cache_to") else "")
              for k in sorted(set(build) - COMPOSE_BUILD_KEYS, key=str)]
    context = str(build.get("context") or "")
    target = (f.parent / context).resolve() if context and not _URL.search(context) and not context.startswith("/") else None
    if target is None or (target != ROOT.resolve() and ROOT.resolve() not in target.parents):
        return errors + [f"{where} builds from {context!r}, which is not a folder of this repository"]
    where_to = target.relative_to(ROOT.resolve()).as_posix()
    if "dockerfile" in build or where_to == ".":
        if build.get("dockerfile") != "Dockerfile.suite" or where_to != ".":
            errors.append(f"{where} builds {build.get('dockerfile', 'Dockerfile')!r} from {context!r}; a suite image is built from "
                          f"Dockerfile.suite at the repository root only ({{context: ../.., dockerfile: Dockerfile.suite}})")
        allowed_args = {"SUITE"}
    elif where_to == EGRESS_CONTEXT:
        allowed_args = set()
    else:
        return errors + [f"{where} builds the Dockerfile of {where_to}; the only builds are Dockerfile.suite and {EGRESS_CONTEXT}"]
    args = build.get("args") or {}
    if isinstance(args, list):
        args = dict(str(a).partition("=")[::2] if "=" in str(a) else (str(a), None) for a in args)
    if not isinstance(args, dict):
        errors.append(f"{where} build.args is neither a mapping nor a list")
        args = {}
    for k, v in args.items():
        if k not in allowed_args:
            errors.append(f"{where} build.args.{k} is not allowed; only {sorted(allowed_args) or 'none'}")
        elif str(v) not in _suites():
            errors.append(f"{where} build.args.SUITE={v!r} is not a suite of agentic_os/suites.py")
    return errors


#: what deploy/egress/Dockerfile may do: the standard-library proxy and forwarder on a public python base, one unprivileged user
_EGRESS_INSTRUCTIONS = {"FROM", "RUN", "COPY", "USER", "EXPOSE", "HEALTHCHECK", "ENTRYPOINT", "CMD"}
_EGRESS_RUN = re.compile(r"useradd --uid [0-9]+ --no-create-home --shell /usr/sbin/nologin [a-z][a-z0-9-]*")


def check_egress_dockerfile() -> list[str]:
    """The Dockerfile of the egress overlay's build, held to the same reading as Dockerfile.suite and a smaller allowlist."""
    path = ROOT / EGRESS_CONTEXT / "Dockerfile"
    name = f"{EGRESS_CONTEXT}/Dockerfile"
    if not path.is_file() or path.is_symlink():
        return [f"{name}: missing or not a regular file"]
    text = _raw_text(path)
    errors = _characters(text, name)
    for m in re.finditer(r"(?im)^[ ]*#[ ]*(syntax|escape|check)[ ]*=.*$", text):
        errors.append(f"{name}: parser directive {m.group(0).strip()!r} is not allowed")
    instructions, parse_errors = _instructions(text, name)
    errors += parse_errors
    froms = 0
    for kw, rest, body in instructions:
        where = f"{name}: {kw} {rest[:80]}".rstrip()
        flags, args = _flags(rest)
        if kw not in _EGRESS_INSTRUCTIONS:
            errors.append(f"{where}: the instruction {kw} is not allowed here; only {sorted(_EGRESS_INSTRUCTIONS)}")
        elif not rest or body is not None:
            errors.append(f"{where}: {kw} without arguments, or with a heredoc")
        elif kw == "FROM":
            froms += 1
            if flags or not re.fullmatch(r"python:[0-9]+\.[0-9]+-slim@sha256:[0-9a-f]{64}", args):
                errors.append(f"{where}: the base is the public python slim image, pinned by its digest (python:N.M-slim@sha256:...)")
        elif kw == "RUN" and (flags or not all(_EGRESS_RUN.fullmatch(re.sub(r" +", " ", s).strip()) for s in re.split(r" *&& *", args))):
            errors.append(f"{where}: not on the RUN allowlist of the egress image (create its unprivileged user only)")
        elif kw == "COPY" and (flags or not all(re.fullmatch(r"[A-Za-z0-9_.-]+", w) and (path.parent / w).is_file()
                                                for w in args.split()[:-1])):
            errors.append(f"{where}: copies only files of {EGRESS_CONTEXT}, without flags")
        if kw == "HEALTHCHECK":
            for url in re.findall(r"(?i)[a-z][a-z0-9+.-]*://[^'\"\s]*", rest):
                if not url.startswith("http://127.0.0.1"):
                    errors.append(f"{where}: the health check calls {url}; only 127.0.0.1")
        elif _URL.search(rest):
            errors.append(f"{where}: names a URL or remote repository")
    if froms != 1:
        errors.append(f"{name}: exactly one FROM")
    return errors


def check_deploy() -> list[str]:
    errors = []
    deploy = ROOT / "deploy" / "apps"
    allowed = first_party_image_names() | IMAGE_NAME_PLACEHOLDERS
    # every YAML file under deploy/apps, in any folder and any case of its suffix (a compose file can be named with -f)
    yamls = [p for p in deploy.rglob("*") if p.suffix.lower() in (".yml", ".yaml") and p.is_file() and not p.is_symlink()
             and p.relative_to(deploy).parts[0] != ".suite"]
    for f in sorted(yamls):
        errors += _compose_structure(f, deploy)
        for svc in _compose_services(f):
            image = str(svc.get("image") or "")
            if image and not _first_party_image(image) and not (image.startswith(PUBLIC_IMAGE_PREFIXES) and re.search(r"@sha256:[0-9a-f]{64}$", image)):
                errors.append(f"{f.relative_to(ROOT)}: image {image} is neither a public first-party image nor a digest-pinned public core")
            build = svc.get("build")
            context = str((build.get("context") if isinstance(build, dict) else build) or "") if build else ""
            if build and (not context or _URL.search(context) or context.startswith("/")):
                errors.append(f"{f.relative_to(ROOT)}: builds from {context!r}; a build context is a relative path in this repository")
    if (ROOT / EGRESS_CONTEXT).exists():
        errors += check_egress_dockerfile()          # the only other build deploy/apps may run (compose.egress.yml)
    for p in sorted(deploy.rglob("*")):
        if p.is_symlink():
            errors.append(f"{p.relative_to(ROOT)}: a symbolic link under deploy/apps (its target is not checked)")
    for f in sorted(p for p in deploy.rglob("*") if p.is_file() and not p.is_symlink()):
        if f.relative_to(deploy).parts[0] == ".suite" or "__pycache__" in f.parts:     # the git-ignored state folder only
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
