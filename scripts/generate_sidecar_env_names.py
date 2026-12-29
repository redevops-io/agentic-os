#!/usr/bin/env python3
"""Generate the list of environment variables the desktop runtime reads (stdlib only).

The desktop launcher starts the runtime sidecar from an allowlisted environment (deploy/launcher/src-tauri/src/
sidecar_env.rs). The sidecar IS the runtime, so it must receive every variable the runtime's own code reads, and
nothing else of the session. This script finds those names in the source and writes them, one per line, to
deploy/launcher/src-tauri/src/runtime_env_names.txt, which the launcher compiles in. tests/test_sidecar_env_names.py
fails when the code reads a name the checked-in file does not list: run this script and commit the result.

What counts as a read (AST, ``agentic_os/`` and ``packaging/sidecar_main.py``, tests excluded):
* ``os.environ.get(X)``, ``os.getenv(X)``, ``os.environ[X]``, ``os.environ.pop/setdefault(X)``, ``X in os.environ``, and
  the same on a mapping that stands for the environment (``env``, ``e``, ``src``, ``environ``, ``self.environ``);
* a call of a small helper whose first parameter is read that way (``_flag(X)``, ``_int_env(X, 3)``, ...), and
  ``managed_secret(X)`` (a managed secret is read from the environment when nothing is stored);
* ``X`` a string literal, a module or class constant holding one (resolved by name across the package), or the loop
  variable of a ``for`` over a tuple of such strings;
* the provider keys the first-run model choice reads (``mission.default_llm._USER_KEY_ENVS``).

Names a process start-up variable could abuse to load code (``LD_*``, ``DYLD_*``, ``PYTHONPATH``, ...) are never listed;
the launcher refuses them in any case. Nor are the development-only switches in ``NEVER_FORWARDED``
(``AGENTIC_OS_DEV_WILDCARD_GRANTS``), which the launcher also refuses by name.

The Mac App Store launcher (cargo feature ``mas``) compiles in a second file, runtime_env_names_mas.txt: the same list without
the names in ``NOT_IN_THE_STORE``, each left out for a stated reason. The Store bundle check ``launcher.no_docker``
(packaging/macos/mas_bundle.py) refuses the bytes "docker", in any case, anywhere in the launcher executable, and the compiled-in
list is such bytes; the generator fails when a name the Store list would carry holds them, so a new one is decided here, by name.
Run: python3 scripts/generate_sidecar_env_names.py [--check]
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
#: development-only switches the runtime reads but a packaged sidecar must never receive (mirrors NEVER_FORWARDED in
#: sidecar_env.rs; the runtime also refuses to start with them in a packaged build or the production profile)
NEVER_FORWARDED = frozenset({"AGENTIC_OS_DEV_WILDCARD_GRANTS"})
#: Mac App Store settings: the Store launcher adds them itself (STORE_ONLY in sidecar_env.rs) and every other build refuses them
#: (the stable agent ports; the distribution marker, which the Store sidecar's runtime hook sets itself)
STORE_ONLY = frozenset({"AGENTIC_OS_AGENT_PORTS", "AGENTIC_OS_DISTRIBUTION"})
#: names a suite service reads from the desktop app's generated model.env, never from the person's session: in the installed app, consent to an
#: outside model endpoint is given in Settings > Models only (agentic_os/llm_env.py), so the launcher does not pass the shell's value on
NOT_FROM_THE_SESSION = frozenset({"REDEVOPS_LLM_ALLOW_EXTERNAL", "REDEVOPS_LLM_MAX_CLASSIFICATION"})
#: names the runtime reads that the Mac App Store launcher does not pass (runtime_env_names_mas.txt leaves them out), with the reason.
#: Every name here must still be read (the generator fails on a stale entry), and the Store list must hold no name containing the
#: bytes the Store bundle check launcher.no_docker refuses (STORE_REFUSED_BYTES).
NOT_IN_THE_STORE = {
    # Read only by the container-engine check (agentic_os/mission/container_runtime.py: which local socket to ask, or "not checked"
    # for a TCP/SSH engine). The Store sidecar runs in the App Sandbox (packaging/stores/macos-mas: app-sandbox + inherit, no
    # temporary file or socket exception), which does not let it connect to an engine socket outside its container, and the Store
    # build has no container feature (the launcher's container commands are compiled out). An app started from Finder or the Dock
    # does not get a shell's value in any case; a person who wants it passed can still name it in AGENTIC_OS_SIDECAR_ENV.
    "DOCKER_HOST": "container-engine check only; the sandboxed Store sidecar cannot reach an engine socket",
}
#: what launcher.no_docker (packaging/macos/mas_bundle.py) refuses in the Store launcher executable, compared case-insensitively
STORE_REFUSED_BYTES = "docker"
OUT = ROOT / "deploy" / "launcher" / "src-tauri" / "src" / "runtime_env_names.txt"
OUT_MAS = ROOT / "deploy" / "launcher" / "src-tauri" / "src" / "runtime_env_names_mas.txt"
SOURCES = [ROOT / "agentic_os", ROOT / "packaging" / "sidecar_main.py"]
NAME = re.compile(r"^[A-Z][A-Z0-9_]*[A-Z0-9]$")
ENV_MAPPINGS = {"os.environ", "environ", "_os.environ", "_o.environ", "self.environ", "env", "e", "src", "environment"}
READ_METHODS = {"get", "pop", "setdefault"}
INJECTION = re.compile(r"^(LD_|DYLD_|BASH_FUNC_|GIT_CONFIG)|^(PYTHONPATH|PYTHONHOME|PYTHONSTARTUP|PYTHONUSERBASE|"
                       r"PYTHONINSPECT|NODE_OPTIONS|NODE_PATH|BASH_ENV|ENV|ZDOTDIR|PROMPT_COMMAND|PERL5OPT|PERL5LIB|"
                       r"RUBYOPT|RUBYLIB|JAVA_TOOL_OPTIONS|_JAVA_OPTIONS|JDK_JAVA_OPTIONS|CLASSPATH|GIT_SSH|GIT_SSH_COMMAND|"
                       r"GIT_EXEC_PATH|GIT_PROXY_COMMAND|EDITOR|VISUAL|PAGER|LESSOPEN|LESSCLOSE|IFS)$")


def _files():
    for src in SOURCES:
        if src.is_file():
            yield src
            continue
        for p in sorted(src.rglob("*.py")):
            rel = p.relative_to(ROOT).as_posix()
            if "__pycache__" in rel or "/tests/" in rel or p.name.startswith("test_"):
                continue
            yield p


def _strings(node, constants) -> set:
    """The env-name strings ``node`` stands for: a literal, a known constant, or a tuple/list of them."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value} if NAME.match(node.value) else set()
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        out = set()
        for elt in node.elts:
            out |= _strings(elt, constants)
        return out
    ident = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else None
    if ident and ident in constants:
        return set(constants[ident])
    return set()


def _constants(trees) -> dict:
    """identifier -> strings, from module- and class-level assignments of a string (or tuple of strings)."""
    out: dict = {}
    for tree in trees:
        scopes = [tree.body] + [n.body for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
        for body in scopes:
            for stmt in body:
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target] if isinstance(stmt, ast.AnnAssign) and stmt.value else []
                for t in targets:
                    if isinstance(t, ast.Name):
                        vals = _strings(stmt.value, {})
                        if vals:
                            out.setdefault(t.id, set()).update(vals)
    return out


def _is_env_mapping(node) -> bool:
    try:
        return ast.unparse(node) in ENV_MAPPINGS or ast.unparse(node).endswith(".environ")
    except Exception:  # noqa: BLE001
        return False


def _reads(tree, constants) -> set:
    names: set = set()
    # helpers whose first parameter is read from the environment
    helpers = {"managed_secret", "_managed_secret"}       # secrets.bootstrap: the environment when nothing is stored
    for fn in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        if not fn.args.args:
            continue
        first = fn.args.args[0].arg if fn.args.args[0].arg not in ("self", "cls") else (fn.args.args[1].arg if len(fn.args.args) > 1 else None)
        if not first:
            continue
        for c in ast.walk(fn):
            if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr in READ_METHODS \
                    and _is_env_mapping(c.func.value) and c.args and isinstance(c.args[0], ast.Name) and c.args[0].id == first:
                helpers.add(fn.name)
    # loop variables bound to tuples of names
    loops = {}
    for f in (n for n in ast.walk(tree) if isinstance(n, (ast.For, ast.comprehension))):
        if isinstance(f.target, ast.Name):
            vals = _strings(f.iter, constants)
            if vals:
                loops.setdefault(f.target.id, set()).update(vals)

    def arg_names(node):
        got = _strings(node, constants)
        if not got and isinstance(node, ast.Name):
            got = set(loops.get(node.id, ()))
        return got

    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and n.args:
            f = n.func
            env_call = (isinstance(f, ast.Attribute) and f.attr in READ_METHODS and _is_env_mapping(f.value)) or \
                       (isinstance(f, ast.Attribute) and f.attr == "getenv") or (isinstance(f, ast.Name) and f.id == "getenv") or \
                       (isinstance(f, ast.Name) and f.id in helpers)
            if env_call:
                names |= arg_names(n.args[0])
        elif isinstance(n, ast.Subscript) and _is_env_mapping(n.value):
            names |= arg_names(n.slice)
        elif isinstance(n, ast.Compare) and len(n.ops) == 1 and isinstance(n.ops[0], (ast.In, ast.NotIn)) \
                and _is_env_mapping(n.comparators[0]):
            names |= arg_names(n.left)
    return names


def runtime_names() -> list:
    """Every name the runtime reads that a packaged sidecar may receive, sorted."""
    trees = []
    for p in _files():
        try:
            trees.append(ast.parse(p.read_text(encoding="utf-8")))
        except SyntaxError:
            continue
    constants = _constants(trees)
    names = set()
    for t in trees:
        names |= _reads(t, constants)
    sys.path.insert(0, str(ROOT))
    try:
        from agentic_os.mission.default_llm import _USER_KEY_ENVS  # noqa: PLC0415
        names |= set(_USER_KEY_ENVS)
    except Exception as e:  # noqa: BLE001
        raise SystemExit(f"cannot import agentic_os.mission.default_llm: {e}")
    return sorted(n for n in names if not INJECTION.search(n) and n not in NEVER_FORWARDED and n not in STORE_ONLY
                  and n not in NOT_FROM_THE_SESSION)


def store_names(names: list) -> list:
    """The Mac App Store launcher's list: ``names`` without NOT_IN_THE_STORE. Fails on a stale exclusion and on a name the Store
    bundle check would refuse."""
    stale = sorted(set(NOT_IN_THE_STORE) - set(names))
    if stale:
        raise SystemExit(f"NOT_IN_THE_STORE lists names the runtime no longer reads: {', '.join(stale)}; remove them")
    out = [n for n in names if n not in NOT_IN_THE_STORE]
    refused = [n for n in out if STORE_REFUSED_BYTES in n.lower()]
    if refused:
        raise SystemExit(f"the Store launcher would carry {', '.join(refused)}, which the Store bundle check launcher.no_docker "
                         "refuses: decide whether the Store sidecar needs it and, if not, add it to NOT_IN_THE_STORE with the reason")
    return out


def _text(head: str, names: list) -> str:
    return head + "".join(n + "\n" for n in names)


def generate() -> str:
    """runtime_env_names.txt: every build but the Mac App Store one."""
    return _text("# Generated by scripts/generate_sidecar_env_names.py: the environment variables the runtime's own code reads.\n"
                 "# The desktop launcher passes these (and nothing else of the session, beyond its base names and\n"
                 "# AGENTIC_OS_SIDECAR_ENV) to the sidecar. Do not edit: run the script and commit the result.\n", runtime_names())


def generate_mas() -> str:
    """runtime_env_names_mas.txt: the Mac App Store launcher's list (runtime_env_names.txt without NOT_IN_THE_STORE)."""
    text = _text("# Generated by scripts/generate_sidecar_env_names.py: the Mac App Store launcher's list (cargo feature mas),\n"
                 "# runtime_env_names.txt without the names NOT_IN_THE_STORE in that script leaves out, for the reasons given\n"
                 "# there. Do not edit: run the script and commit the result.\n", store_names(runtime_names()))
    assert STORE_REFUSED_BYTES not in text.lower(), "the Store list's text holds bytes launcher.no_docker refuses"
    return text


def main(argv) -> int:
    outputs = ((OUT, generate()), (OUT_MAS, generate_mas()))
    if "--check" in argv:
        stale = [out for out, text in outputs if not out.is_file() or out.read_text(encoding="utf-8") != text]
        for out in stale:
            print(f"{out.relative_to(ROOT)} is out of date: run python3 scripts/generate_sidecar_env_names.py", file=sys.stderr)
        return 1 if stale else 0
    for out, text in outputs:
        out.write_text(text, encoding="utf-8")
        print(f"wrote {out.relative_to(ROOT)} ({text.count(chr(10)) - 3} names)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
