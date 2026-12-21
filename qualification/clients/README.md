# Codex client qualification

Run from the kernel checkout inside a disposable Linux container with networking disabled, a verified packaged sidecar, Python 3.12 with test dependencies, Node and Codex on PATH. Do not mount a real profile. The explicit suite needs no provider account or model and starts no model turn.

```sh
NR_PACKAGED_SIDECAR=/pkg/usr/bin/redevops-sidecar python -m pytest -o addopts= -q qualification/clients/codex_gateway.py
```

Require **two passes** for package evidence. The first uses the source sidecar. The second invokes the package's own connect, status and disconnect commands. Each launches an isolated [Codex app server](https://developers.openai.com/codex/app-server/) and uses its MCP client with the Node bridge, checks discovery, compares the project list against REST and repeats the read after revocation. The comparison tests transport parity. It does not verify an accounting outcome. Keep the test explicit because client binaries and package versions must be pinned independently of kernel CI.

Proxmox baseline on 21 December 2026 used Codex 0.179.0 for Linux x64, Node 20 and [the published Debian asset](https://github.com/redevops-io/agentic-os/releases/tag/r0prime-v0.1.12) with SHA-256 `c40db66e10ea9cdbf5a2d6f587c2961dd6abc2687db65b4dc43e09f612fc6e02`. Its Debian control version is **0.1.11**. Record the asset identity separately from the tag. No certification of 0.1.12, Store, Windows or macOS builds follows from this check.

## Linux GUI check

Use an isolated Ubuntu 24.04 test container with a fresh non-root home, the verified Debian package, Xvfb, AT-SPI, python3-pyatspi, D-Bus and no network except loopback. Ensure there is no host display, home, session bus or credential mount. In a private D-Bus session with Xvfb listening only locally, run the following after setting DISPLAY.

```sh
/usr/bin/agentic-r0prime &
launcher=$!
# Wait for the launcher to render in the private test desktop.
python3 qualification/clients/linux_launcher.py "$launcher"
```

The check requires the English launcher labels and an idle service. It targets only the start and stop controls in that process and its direct WebKit child. It compares fresh accessible objects and process start times, never sends global input and never reads the launch URL. The installed CLI confirms the gateway state. A temporary Projects grant exercises the read, a denied Missions read and revocation against the running server. Discard the whole container afterwards. This is an accessibility-based package test only. It grants no desktop control to external agents.

## Direct macOS package

The packaged case also passed with the signed direct distribution 0.1.11 and installed Codex 0.179.0 in a disposable Mac profile. The sandbox restricted networking to loopback and withheld the ordinary home and keychain. Use the package executable only under equivalent isolation. TMPDIR must point into the disposable home for the self-extracting package. The Store build uses a different signed launcher and agent protocol. This check does not qualify it.

## Connected Projects approval preview

Use a disposable, network-disabled browser runner with the kernel test dependencies,
Playwright and Chromium. Build trusted redevops-projects source (tested at
12a54986b8cd3ce39dadfff52c1acaa44f31d1fa) with its locked npm dependencies.
The default sample build omits the workflow API. Use the same-origin build below
in a separate checkout. Leave the shipped UI and Projects image pins unchanged.

    (cd "$PROJECTS_SOURCE" && VITE_PROJECTS_API=/ npm run build)
    PROJECTS_PREVIEW_DIST="$PROJECTS_SOURCE/dist" python -m pytest qualification/clients/projects_preview.py

The browser launches through the operator session. The test uses hosted kernel
routes and synthetic books to check separate approval and readback. The real
two-person ERPNext journey remains a separate acceptance gate.
