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
(``AGENTIC_OS_DEV_WILDCARD_GRANTS``), which the launcher also refuses by name. Run: python3 scripts/generate_sidecar_env_names.py [--check]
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
OUT = ROOT / "deploy" / "launcher" / "src-tauri" / "src" / "runtime_env_names.txt"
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


def generate() -> str:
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
    names = sorted(n for n in names if not INJECTION.search(n) and n not in NEVER_FORWARDED and n not in STORE_ONLY
                   and n not in NOT_FROM_THE_SESSION)
    head = ("# Generated by scripts/generate_sidecar_env_names.py: the environment variables the runtime's own code reads.\n"
            "# The desktop launcher passes these (and nothing else of the session, beyond its base names and\n"
            "# AGENTIC_OS_SIDECAR_ENV) to the sidecar. Do not edit: run the script and commit the result.\n")
    return head + "".join(n + "\n" for n in names)


def main(argv) -> int:
    text = generate()
    if "--check" in argv:
        if OUT.read_text(encoding="utf-8") != text:
            print(f"{OUT.relative_to(ROOT)} is out of date: run python3 scripts/generate_sidecar_env_names.py", file=sys.stderr)
            return 1
        return 0
    OUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)} ({text.count(chr(10)) - 3} names)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
