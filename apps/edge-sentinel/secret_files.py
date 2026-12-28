"""Secrets from files: `NAME_FILE=/run/secrets/x` fills `NAME` from that file (Docker/Kubernetes secrets).

An explicitly set `NAME` always wins. A named file that cannot be read stops the start with a clear message, so a
mis-mounted secret is a startup failure and never a silently unauthenticated app. Only the variables listed here are
read this way; the value is never logged.

Where the value goes: the app's own credentials (the operator and partner passwords, the CrowdSec keys) are kept with
the app's private settings (agentic_os.app_kit.app_env), which the app's modules read with `SETTINGS.get`; they are not
put into the process environment. The two platform secrets (`AGENTIC_OS_CONTROL_TOKEN`, `AGENTIC_OS_APPROVAL_SECRET`)
are read by the platform kernel from the process environment, so they are still set there. A third value reaches the
environment the same way: with SENTINEL_REQUIRE_AUTH on and no kernel operator pair set,
`auth.align_kernel_operator_credential` copies the app's operator user and password into OPERATOR_BASIC_AUTH_USER /
OPERATOR_BASIC_AUTH_PASS, which the kernel's route authorization reads there."""
from __future__ import annotations

import os

SECRET_NAMES = ("SENTINEL_BASIC_AUTH_PASS", "PARTNERS_BASIC_AUTH_PASS", "CROWDSEC_BOUNCER_KEY",
                "CROWDSEC_MACHINE_PASSWORD", "AGENTIC_OS_CONTROL_TOKEN", "AGENTIC_OS_APPROVAL_SECRET")
#: read by the platform kernel from the process environment (no *_FILE support there yet)
PLATFORM_NAMES = ("AGENTIC_OS_CONTROL_TOKEN", "AGENTIC_OS_APPROVAL_SECRET")


class SecretFileError(RuntimeError):
    pass


def _settings():
    from agentic_os.app_kit.app_env import app_settings  # noqa: PLC0415
    return app_settings(os.path.dirname(os.path.abspath(__file__)))


def load_file_secrets(env=None) -> list:
    """Fill each unset NAME from NAME_FILE. Returns the names that were filled. With ``env`` (a mapping) everything is
    read from and written to it; otherwise NAME_FILE is read from the environment or the app's .env, and the value goes
    to the app's private settings (the two platform secrets to the environment)."""
    settings = _settings() if env is None else None
    src = os.environ if env is None else env

    def current(name):
        return str(src.get(name, "") or (settings.get(name, "") if settings else "") or "").strip()
    filled = []
    for name in SECRET_NAMES:
        path = current(name + "_FILE")
        if not path or current(name):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                value = f.read().strip()
        except OSError as e:
            raise SecretFileError(f"{name}_FILE is set but the file cannot be read ({e.strerror or type(e).__name__})") from None
        if not value:
            raise SecretFileError(f"{name}_FILE is set but the file is empty")
        if settings is not None and name not in PLATFORM_NAMES:
            settings.fill(name, value)
        else:
            src[name] = value
        filled.append(name)
    return filled
