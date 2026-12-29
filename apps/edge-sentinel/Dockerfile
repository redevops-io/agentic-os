# edge-sentinel — FastAPI agent layer + MD3 SOC dashboard over a real CrowdSec core.
FROM python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1

WORKDIR /app

# docker CLI (static binary) so `cscli` (alerts/bans) CAN be exec'd into the CrowdSec container when an operator
# provides Docker access (a restricted, operator-supplied proxy or a separate worker; see the README, "Docker access").
# Decisions/health are read purely over the LAPI and need none of this; without Docker access the alert feed
# shows as unavailable.
ARG DOCKER_CLI_VERSION=27.3.1
ARG TRIVY_VERSION=0.75.0
ARG TRIVY_SHA256=c6e65abddb348e25f10549df887045629cf28cc72453cd1c63acb717316b3f3f
ARG SYFT_VERSION=1.54.1
ARG SYFT_SHA256=c069905b391cc4c20a5ba65ad5c10be2a7ba074f8ea6ad203e24d14e303dad47
ARG COSIGN_VERSION=3.1.3
ARG COSIGN_SHA256=4629c757b7618056f8ddd7e2625ae9fdd94c0372a65049520bc7d9df9efc7f71
ARG INSTALL_DOCKER_CLI=0
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates git \
    && if [ "$INSTALL_DOCKER_CLI" = "1" ]; then \
         curl -fsSL "https://download.docker.com/linux/static/stable/x86_64/docker-${DOCKER_CLI_VERSION}.tgz" -o /tmp/docker.tgz \
         && tar -xzf /tmp/docker.tgz -C /tmp \
         && mv /tmp/docker/docker /usr/local/bin/docker \
         && rm -rf /tmp/docker /tmp/docker.tgz; \
       fi \
    # Supply-chain inspection (Phase 2): Trivy (CVEs/secrets/IaC/SBOM) + Syft (SBOM) + Cosign. The
    # SupplyChainScanner shells out to these; Trivy's vuln DB downloads on first scan (cached in-container).
    # PINNED release artifacts, each verified against a sha256 recorded HERE (no `curl | sh` from a moving
    # `main`, no `latest`). To bump a tool: change the VERSION and SHA256 ARGs together (sha256 from the
    # release's *_checksums.txt) -- a mismatch fails the build.
    && curl -fsSL -o /tmp/trivy.tgz "https://github.com/aquasecurity/trivy/releases/download/v${TRIVY_VERSION}/trivy_${TRIVY_VERSION}_Linux-64bit.tar.gz" \
    && echo "${TRIVY_SHA256}  /tmp/trivy.tgz" | sha256sum -c - \
    && tar -xzf /tmp/trivy.tgz -C /usr/local/bin trivy \
    && curl -fsSL -o /tmp/syft.tgz "https://github.com/anchore/syft/releases/download/v${SYFT_VERSION}/syft_${SYFT_VERSION}_linux_amd64.tar.gz" \
    && echo "${SYFT_SHA256}  /tmp/syft.tgz" | sha256sum -c - \
    && tar -xzf /tmp/syft.tgz -C /usr/local/bin syft \
    # Cosign -- sign SBOMs/images (the Lightwell "attest at the pinned version" step)
    && curl -fsSL -o /usr/local/bin/cosign "https://github.com/sigstore/cosign/releases/download/v${COSIGN_VERSION}/cosign-linux-amd64" \
    && echo "${COSIGN_SHA256}  /usr/local/bin/cosign" | sha256sum -c - \
    && chmod +x /usr/local/bin/cosign \
    && rm -f /tmp/trivy.tgz /tmp/syft.tgz \
    && apt-get purge -y curl && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# The agentic-os KERNEL is pinned HERE (single source, overridable) rather than in requirements.txt, so
# the image tracks a known kernel tag instead of a stale commit. Override at build time, e.g.
#   docker build --build-arg KERNEL_REF=main .   (or a newer release tag)
ARG KERNEL_REF=v0.8.8
RUN pip install --no-cache-dir "agentic-os @ https://github.com/redevops-io/agentic-os/archive/${KERNEL_REF}.tar.gz"

# Copy ALL python modules into an importable PACKAGE. app.py uses package-relative imports
# (`from . import core`, live, auth, netbird, portabase, deploy_scan, permissions_ui, operator, …),
# so a flat `app:app` cannot resolve them; and the source dir name (apps/edge-sentinel) has a
# hyphen, which is not a valid module name. Re-home the modules under a valid package name.
COPY *.py ./edge_sentinel/
COPY config_contract.json ./edge_sentinel/
COPY ui/ ./edge_sentinel/ui/
COPY soc2/*.py ./edge_sentinel/soc2/
COPY soc2/sources/*.py ./edge_sentinel/soc2/sources/
RUN touch edge_sentinel/__init__.py

# Live data config is injected at runtime (compose env or --env-file the seed .env):
#   CROWDSEC_LAPI_URL, CROWDSEC_BOUNCER_KEY, CROWDSEC_CONTAINER, CROWDSEC_FRONT_URL
# Notes for containerized runs:
#   * CROWDSEC_LAPI_URL should point at the CrowdSec service on the shared docker
#     network (e.g. http://crowdsec:8080), not localhost.
#   * The `triage`/`approve_block`/alerts path shells out to `cscli` via the docker CLI, which needs Docker access
#     (do not mount the raw /var/run/docker.sock; see the README, "Docker access"). Decisions are read purely over
#     the LAPI bouncer key and need none.
# Run as an unprivileged user; /app and /data are writable by it (state lives under $HOME or /data).
RUN useradd --system --uid 10001 --create-home --home-dir /home/app app \
 && mkdir -p /cache /data/sentinel-state && chown -R app:app /app /data \
 && chown -R 10001:10001 /cache /data/sentinel-state
RUN printf '#!/bin/sh\n[ -w /data ] || { echo "/data is not writable by uid 10001; see apps/README.md (Upgrading images)" >&2; exit 1; }\nexec "$@"\n' > /usr/local/bin/aos-entrypoint \
 && chmod 755 /usr/local/bin/aos-entrypoint
# A container is reachable by design: it refuses to start on an UNSET permissions setting. Run it with -e AGENTIC_OS_PERMISSIONS=1 (after `agentic-os permissions init`) to enforce
# grants, or -e AGENTIC_OS_PERMISSIONS=off to run deliberately without authorization (standalone). See docs/PERMISSIONS_MIGRATION.md section 19.
ENV AGENTIC_OS_REQUIRE_PERMISSIONS_SETTING=1
ENTRYPOINT ["aos-entrypoint"]
USER 10001:10001
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request as u; u.urlopen('http://127.0.0.1:%s/health' % os.environ['PORT'], timeout=3)"
ENV PORT=8203 PYTHONPATH=/app
# The bind is declared, not hard-coded (P9): the image says it binds every interface — inside a network
# namespace that is how a container is served — and the app's startup guard checks that declaration before
# a single request is served. What the image deliberately does NOT do is enable exposure for you:
# SENTINEL_ALLOW_EXPOSURE is the deployment's decision, made on the run/compose command together with an
# operator credential (independently enforced on every execution route), e.g.
#   docker run -e SENTINEL_ALLOW_EXPOSURE=1 -e SENTINEL_BASIC_AUTH_USER=... -e SENTINEL_BASIC_AUTH_PASS=... ...
# A deliberately open read-only demo (execution stays authenticated and dry-run) must say so itself:
#   -e SENTINEL_ALLOW_UNAUTHENTICATED_EXPOSURE=1
# BREAKING by design: this image, started WITHOUT that deployment decision, refuses to come up.
ENV SENTINEL_BIND_HOST=0.0.0.0
EXPOSE 8203

# Shell form so the declared bind host and port above are the ones actually bound. `exec` is what makes that safe:
# the shell replaces itself with uvicorn, so uvicorn is still PID 1 and still receives SIGTERM for the graceful
# shutdown the container depends on. The app module is quoted because the kernel entrypoint guard
# (tests/test_app_dockerfiles.py) requires the package-qualified target to appear quoted, and a JSON-array CMD
# would escape those quotes; a flat `app:app` target cannot resolve the package-relative imports.
CMD exec uvicorn "edge_sentinel.app:app" --host "$SENTINEL_BIND_HOST" --port "$PORT"
