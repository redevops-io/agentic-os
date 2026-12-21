# Codex client qualification

Run from the kernel checkout inside a disposable Linux container with networking disabled, a verified packaged sidecar, Python 3.12 with test dependencies, Node and Codex on PATH. Do not mount a real profile. The explicit suite needs no provider account or model and starts no model turn.

```sh
NR_PACKAGED_SIDECAR=/pkg/usr/bin/redevops-sidecar python -m pytest -o addopts= -q qualification/clients/codex_gateway.py
```

Require **two passes** for package evidence. The first uses the source sidecar. The second invokes the package's own connect, status and disconnect commands. Each launches an isolated [Codex app server](https://developers.openai.com/codex/app-server/) and uses its MCP client with the Node bridge, checks discovery, compares the project list against REST and repeats the read after revocation. The comparison tests transport parity. It does not verify an accounting outcome. Keep the test explicit because client binaries and package versions must be pinned independently of kernel CI.

Proxmox baseline on 21 December 2026 used Codex 0.179.0 for Linux x64, Node 20 and [the published Debian asset](https://github.com/redevops-io/agentic-os/releases/tag/r0prime-v0.1.12) with SHA-256 `c40db66e10ea9cdbf5a2d6f587c2961dd6abc2687db65b4dc43e09f612fc6e02`. Its Debian control version is **0.1.11**. Record the asset identity separately from the tag. No certification of 0.1.12, Store, Windows or macOS builds follows from this check.
