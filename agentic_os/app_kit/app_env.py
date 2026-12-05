"""An app's own settings file (``apps/<app>/.env``), read without putting its credentials into the process environment.

An app's ``seed.py`` writes the URLs and API keys of the service it drives into ``apps/<app>/.env``. The app's modules used
to copy every line of it into ``os.environ``, so the keys became part of the environment of the whole process: every
library in it could read them and every child process it started inherited them.

``app_settings(directory)`` reads the file once and splits it by name:

* a name that reads as a credential (``agentic_os._platform.child_env.looks_like_credential``: ``*_API_KEY``, ``*_TOKEN``,
  ``*_PASSWORD``, ``*_SECRET``, connection URLs, ...) stays in this object, in memory. The app's own modules read it
  with ``settings.get(name)``; nothing else in the process sees it and no child inherits it;
* any other name is configuration (a URL of a front end, an account id, a file path) and is still set in ``os.environ``
  when the environment does not already have it, exactly as before, because library code reads such settings there.

``settings.get(name, default)`` gives the environment's value when the environment has the name (a deployment setting
wins over the file, as before), else the file's value, else ``default``.

The credential names found in a file are logged once by name (never by value): the file is plaintext on disk, and the
place for such a value is the deployment's secret store. A platform setting that agentic_os itself reads from the
environment (``OPENAI_API_KEY``, ``OPERATOR_BASIC_AUTH``, ...) is not taken from an app's ``.env`` any more; set it in the
process environment or the secret store.
"""
from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Dict, Optional, Tuple

from agentic_os._platform.child_env import looks_like_credential

log = logging.getLogger("agentic_os.app_env")

_LOCK = threading.Lock()
_BY_PATH: Dict[str, "AppSettings"] = {}


def _parse(text: str) -> Dict[str, str]:
    """The apps' historical format, unchanged: ``KEY=value`` per line, surrounding blanks stripped, ``#`` comments and
    lines without ``=`` skipped; no quote handling, no ``export`` prefix."""
    out: Dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out.setdefault(k.strip(), v.strip())
    return out


def _read(path: Path) -> Optional[str]:
    """The file's text, or None when there is no file."""
    return path.read_text() if path.exists() else None


class AppSettings:
    """The settings of one app's ``.env``: credentials kept here, configuration set in ``os.environ`` (see module doc)."""

    def __init__(self, path: Path, values: Dict[str, str]):
        self.path = path
        self._private = {k: v for k, v in values.items() if looks_like_credential(k)}
        self.config_names: Tuple[str, ...] = tuple(k for k in values if k not in self._private)

    @property
    def credential_names(self) -> Tuple[str, ...]:
        """The names this file holds that read as credentials (plaintext on disk; kept out of the environment)."""
        return tuple(self._private)

    def get(self, name: str, default: Optional[str] = None) -> Optional[str]:
        """The environment's value when it has ``name``, else this file's value, else ``default``."""
        if name in os.environ:
            return os.environ[name]
        return self._private.get(name, default)


def app_settings(directory: "str | os.PathLike[str]") -> AppSettings:
    """The settings of ``<directory>/.env``, read once per version of the file (every module of the app shares the same
    object). A missing file gives empty settings."""
    path = Path(directory).resolve() / ".env"
    try:
        st = path.stat()
        key = f"{path}\0{st.st_mtime_ns}\0{st.st_size}"         # a rewritten file (seed.py) is read again
    except OSError:
        key = str(path)
    with _LOCK:
        cached = _BY_PATH.get(key)
        if cached is not None:
            return cached
        try:
            text = _read(path)
            values = _parse(text) if text is not None else {}
        except OSError as e:
            log.warning("%s could not be read (%s); the app uses its environment only", path, type(e).__name__)
            values = {}
        settings = AppSettings(path, values)
        for name in settings.config_names:
            os.environ.setdefault(name, values[name])
        if settings.credential_names:
            log.warning("%s holds credentials in plaintext (%s); they are given to this app's own code only and are not "
                        "put into the process environment. Move them to the secret store (docs/SECRETS.md).",
                        path, ", ".join(sorted(settings.credential_names)))
        _BY_PATH[key] = settings
        return settings


def _reset_for_tests() -> None:
    with _LOCK:
        _BY_PATH.clear()
