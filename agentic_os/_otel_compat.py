"""FastAPI 0.142 to 0.165.1 with opentelemetry-api 1.46 or newer: every request fails with a TypeError.

OpenTelemetry 1.46 moved its log API to ``opentelemetry.logs`` and made the arguments of ``get_logger`` keyword-only. ``opentelemetry._logs``
remains as a deprecated alias, and FastAPI uses it the old way. Two things are restored, for users of that alias only:

* ``opentelemetry._logs.get_logger`` takes its old positional arguments again;
* the provider that stands in while no log provider is set is known by its old name, so FastAPI can tell that none is set.

Nothing happens with another OpenTelemetry version, or without it. Remove this when the oldest supported FastAPI no longer needs it."""
from __future__ import annotations

import importlib.util
import warnings


def apply() -> bool:
    """Returns whether anything was restored."""
    try:
        if importlib.util.find_spec("opentelemetry.logs") is None:          # before 1.46, or not installed
            return False
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            from opentelemetry import _logs
            from opentelemetry.logs import _internal
    except (ImportError, ValueError):
        return False
    current = _logs.get_logger
    if getattr(current, "_agentic_os", False):
        return True

    def get_logger(name, version=None, logger_provider=None, schema_url=None, attributes=None):
        return current(name, version=version, logger_provider=logger_provider, schema_url=schema_url, attributes=attributes)
    get_logger._agentic_os = True  # type: ignore[attr-defined]
    _logs.get_logger = get_logger
    provider = getattr(_internal, "ProxyLoggerProvider", None)
    if provider is not None:
        provider.__module__ = "opentelemetry._logs._internal"
    return True
