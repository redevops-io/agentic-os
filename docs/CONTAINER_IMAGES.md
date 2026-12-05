# Running the published container images

Two images are published for each release, for `linux/amd64` and `linux/arm64`:

| Image | What it runs | Port in the container |
|---|---|---|
| `ghcr.io/redevops-io/redevops-runtime:<version>` | the control plane (`agentic_os.control_plane`): fleet, permissions, missions | 8080 |
| `ghcr.io/redevops-io/redevops-projects:<version>` | the Projects UI and API (`agentic-os-projects`), behind a one-time sign-in link | 8787 (`PROJECTS_PORT`) |

`<version>` is the release without the `v`, for example `0.7.0rc2`. Each image runs as uid 10001 and **exits at start unless
`AGENTIC_OS_PROFILE` is set**: `development` for an evaluation, or `production` for anything that acts on real systems. The commands below
were run with the `0.7.0rc2` images. To upgrade an existing installation, follow [UPGRADING.md](UPGRADING.md) first.

## The control plane (`redevops-runtime`)

The grant store needs a key, `PERMISSIONS_KEY`; without it the container exits at start. Create it once and keep the file outside any
repository (the key is not printed):

```sh
mkdir -m 700 keys
docker run --rm --user "$(id -u)" -v "$PWD/keys:/out" ghcr.io/redevops-io/redevops-runtime:0.7.0rc2 \
  agentic-os permissions key --env-file /out/permissions.env
```

Then start it with its state on a named volume:

```sh
docker run -d --name control-plane -p 127.0.0.1:8080:8080 \
  -e AGENTIC_OS_PROFILE=development \
  -e AGENTIC_OS_HOME=/data -e PERMISSIONS_DIR=/data/permissions \
  --env-file keys/permissions.env \
  -v agentic_os_data:/data \
  ghcr.io/redevops-io/redevops-runtime:0.7.0rc2
curl http://127.0.0.1:8080/health
```

For `production`, also set `AGENTIC_OS_AUTHORITY_DB=/data/authority.db` and `AGENTIC_OS_REPLAY_DB=/data/replay.db`. In this image the
mission service of the built-in pilot operators does not start under `production` (`/missions` answers 404 and the server's log says why);
`/health`, the fleet and the permissions routes do. The fleet routes answer 503 until `AGENTIC_OS_CONTROL_TOKEN` or `AGENTIC_OS_API_KEY`
is set. The root `docker-compose.yml` runs the same server from source; its comments describe every setting.

## The Projects server (`redevops-projects`)

```sh
docker run -d --name projects -p 127.0.0.1:8787:8787 \
  -e AGENTIC_OS_PROFILE=production \
  -e AGENTIC_OS_REPLAY_DB=/state/replay.db -e AGENTIC_OS_AUTHORITY_DB=/state/authority.db \
  -v projects_state:/state \
  ghcr.io/redevops-io/redevops-projects:0.7.0rc2
docker logs projects        # the one-time sign-in link, valid for 300 s
```

* `production` needs `AGENTIC_OS_REPLAY_DB` on the volume: without it the server stops with `ReplayProtectionNotDurable`.
  `AGENTIC_OS_AUTHORITY_DB` keeps the authority of connected agents. With `development` neither is required.
* Every API route, health included, answers 401 until a browser opens the one-time link printed at start. The page at `/` answers
  without it and is what the image's health check reads.
* **Publish the port under the same number it has in the container.** The server accepts only the `Host` values `127.0.0.1:<port>` and
  `localhost:<port>` of the port it listens on, and answers 400 to any other. To use another port, set `PROJECTS_PORT` to it and publish
  that same number (`-e PROJECTS_PORT=9000 -p 127.0.0.1:9000:9000`).
* To serve it under a host name, add each exact `Host` value, port included, to `PROJECTS_ALLOWED_HOSTS` (comma separated, for example
  `PROJECTS_ALLOWED_HOSTS=apps.example.com:8787`). The container listens on all interfaces and says so at start; it serves plain HTTP,
  so put TLS in front of it before you publish it beyond `127.0.0.1`.
* Approvals, applications, connected agents and the audit log of agents' calls are kept where you point them, on the same volume:
  `AGENTIC_OS_WRITES_DIR=/state/writes`, `AGENTIC_OS_APPS=1`, `AGENTIC_OS_LOCAL_AGENTS_DIR=/state/agents`,
  `AGENT_GATEWAY_AUDIT_PATH=/state/gateway-audit.jsonl`. With these the server started under `production`.
* Behind your own authentication instead of the one-time link: `AGENTIC_OS_LOCAL_CAPABILITY=off`, as described in
  [UPGRADING.md](UPGRADING.md#self-hosted-projects-server-agentic-os-projects-from-04).
