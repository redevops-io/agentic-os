"""The merge gate tests what ships: its install line includes every extra the packaged service is built with (packaging/verify-pins.py
BUILT_EXTRAS). It installed dev, duckdb and mcp only, so the demo-isolation tests never ran with the connectors the app ships, and two of
them fail with those installed."""
from __future__ import annotations

import importlib.util
import re
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def built_extras():
    spec = importlib.util.spec_from_file_location("verify_pins", REPO / "packaging" / "verify-pins.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.BUILT_EXTRAS


def test_the_merge_gate_installs_every_extra_the_packaged_service_is_built_with():
    workflow = (REPO / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    kernel = workflow[: workflow.index("Full kernel suite")]
    installed = set()
    for extras in re.findall(r'pip install -e "\.\[([a-z,]+)\]"', kernel):
        installed |= set(extras.split(","))
    optional = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["optional-dependencies"]
    for extra in built_extras():
        # an extra is covered by its own name, or by installed extras that already require each of its dependencies ("documents" is in "dev")
        covered = extra in installed or all(any(dep in optional.get(i, []) for i in installed) for dep in optional[extra])
        assert covered, f"the packaged service is built with the extra {extra!r} and the merge gate does not install it (it installs {sorted(installed)})"
