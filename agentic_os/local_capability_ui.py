"""UI side of the local capability gate: serve the vendored Projects UI's ``index.html`` with one extra
``<script>`` tag in front of the bundle, plus that script (``local_capability_shim.js``).

The vendored bundle itself is NOT modified: the tag is injected at serve time, so a rebuilt bundle
(``scripts/build_projects_ui.sh``) or a ``$PROJECTS_UI_DIR`` override keeps working unchanged. The shim
exchanges the launch code in the URL fragment for a session and adds the CSRF header to the bundle's
same-origin ``/api`` fetches (the bundle has exactly two ``fetch`` call sites and sets no auth header).
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .local_capability import public_ui_paths

SHIM_URL_PATH = "/local-capability-shim.js"
_SHIM_FILE = Path(__file__).resolve().parent / "local_capability_shim.js"


def inject_shim_tag(html: str, base_path: str = "") -> str:
    tag = f'<script src="{base_path}{SHIM_URL_PATH}"></script>'
    if SHIM_URL_PATH in html:
        return html
    out, n = re.subn(r"(<head[^>]*>)", lambda m: m.group(1) + tag, html, count=1, flags=re.I)
    return out if n else tag + html


def shim_source() -> bytes:
    """The shim; served by a container image, its words point to the server's own output (there is no app window to go back to).
    Served by the Mac App Store build, they name the app as its App Store record does ("rAIls Apps", not the default build's
    product name), and the sign-in panel does not offer "Running the server yourself?": that build's server is started only by its own
    window (docs/EDITIONS.md). Every other build serves the file unchanged."""
    from .distribution import STORE_NAME, is_mac_app_store
    from .user_context.store import in_container
    raw = _SHIM_FILE.read_bytes()
    if in_container():
        return raw.replace(b"var IN_CONTAINER = false;", b"var IN_CONTAINER = true;", 1)
    if is_mac_app_store():
        name = STORE_NAME.encode("ascii")
        return (raw.replace(b"Agentic Apps R0-prime window", name + b" window").replace(b"local Agentic Apps service", b"local " + name + b" service")
                .replace(b"var STORE_BUILD = false;", b"var STORE_BUILD = true;", 1))
    return raw


def install_ui_bootstrap(app: Any, ui_dir: Any, base_path: str = "") -> frozenset:
    """Register ``/``, ``/index.html`` (shim injected), the shim route and the ``/about/`` pages ahead of the static mount.
    Returns the exact set of public (unauthenticated GET) paths."""
    from fastapi.responses import HTMLResponse, Response
    ui = Path(ui_dir)

    def _index() -> HTMLResponse:
        html = (ui / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(inject_shim_tag(html, base_path), headers={"Cache-Control": "no-cache"})

    def _shim() -> Response:
        return Response(shim_source(), media_type="text/javascript; charset=utf-8",
                        headers={"Cache-Control": "no-cache"})

    app.add_api_route("/", _index, methods=["GET"], include_in_schema=False)
    app.add_api_route("/index.html", _index, methods=["GET"], include_in_schema=False)
    app.add_api_route(SHIM_URL_PATH, _shim, methods=["GET"], include_in_schema=False)
    # The About and licences pages (about_ui.py): exact paths, static, public, read-only; they join the public set below.
    from .about_ui import install_about
    about_paths = install_about(app, base_path)
    return public_ui_paths(ui, extra=("/", "/index.html", SHIM_URL_PATH, *about_paths))
