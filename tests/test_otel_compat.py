"""FastAPI calls opentelemetry's old log API; opentelemetry-api 1.46 changed it. The environment here may have an older one, or none, so the
new one is simulated in a process of its own. A request through the installed versions is checked as well."""
from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPAT = ROOT / "agentic_os" / "_otel_compat.py"

NEW_API = '''
class ProxyLoggerProvider: ...
def get_logger(name, *, version=None, schema_url=None, attributes=None, logger_provider=None):
    return (name, version, schema_url, attributes, logger_provider)
'''


def run(tmp_path, code):
    head = (f"import sys, importlib.util as u\nsys.path.insert(0, {str(tmp_path)!r})\n"
            f"s = u.spec_from_file_location('compat', {str(COMPAT)!r}); compat = u.module_from_spec(s); s.loader.exec_module(compat)\n")
    done = subprocess.run([sys.executable, "-I", "-S", "-c", head + textwrap.dedent(code)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout.split("\n")


def test_the_old_call_and_the_old_name_work_with_the_new_api(tmp_path):
    (tmp_path / "opentelemetry" / "logs" / "_internal").mkdir(parents=True)
    (tmp_path / "opentelemetry" / "_logs").mkdir()
    (tmp_path / "opentelemetry" / "logs" / "_internal" / "__init__.py").write_text(NEW_API)
    (tmp_path / "opentelemetry" / "logs" / "__init__.py").write_text("from ._internal import get_logger\n")
    (tmp_path / "opentelemetry" / "_logs" / "__init__.py").write_text("from opentelemetry.logs import get_logger\n")
    out = run(tmp_path, '''
        print(compat.apply(), compat.apply())
        from opentelemetry import _logs, logs
        from opentelemetry.logs._internal import ProxyLoggerProvider
        print(_logs.get_logger("fastapi", "1.0", "provider", schema_url="s"))
        print(_logs.get_logger("fastapi", version="1.0", logger_provider="provider"))
        print(ProxyLoggerProvider.__module__)
        try: logs.get_logger("a", "1.0")
        except TypeError: print("the new API itself is unchanged")
    ''')
    assert out[:5] == ["True True", "('fastapi', '1.0', 's', None, 'provider')", "('fastapi', '1.0', None, None, 'provider')",
                       "opentelemetry._logs._internal", "the new API itself is unchanged"]


def test_nothing_happens_without_opentelemetry_or_with_an_older_one(tmp_path):
    assert run(tmp_path, "print(compat.apply())")[0] == "False"
    (tmp_path / "opentelemetry" / "_logs").mkdir(parents=True)
    (tmp_path / "opentelemetry" / "_logs" / "__init__.py").write_text("get_logger = len\n")
    assert run(tmp_path, "print(compat.apply())\nfrom opentelemetry import _logs\nprint(_logs.get_logger is len)")[:2] == ["False", "True"]


def test_a_request_is_answered_by_the_installed_versions():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import agentic_os  # noqa: F401
    app = FastAPI()
    app.get("/")(lambda: {"ok": True})
    assert TestClient(app).get("/").json() == {"ok": True}
