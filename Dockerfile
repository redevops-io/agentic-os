# Base pinned by the index digest (python 3.12.16-slim-trixie, multi-arch: linux/amd64 + linux/arm64).
# Re-pinned for zlib1g 1:1.3.dfsg+really1.3.1-1+deb13u1 (python:3.12-slim pushed 2026-11-28), the pin of the published 0.6.2 images (commit 9ac2a45b). Previous pin: sha256:4840d514c583a4d3d8cad3940e68dee6f0f6f3635c12fcd0a3d74c21a5b93a54.
# Bump deliberately: docker buildx imagetools inspect python:3.12-slim
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
WORKDIR /app
# Reproducible builds: pass --build-arg SOURCE_DATE_EPOCH=<unix time> (and --output ...,rewrite-timestamp=true).
# Python then writes checked-hash .pyc files instead of mtime-stamped ones; unset, nothing changes.
ARG SOURCE_DATE_EPOCH
# hatch_build.py is the wheel build hook named in pyproject.toml; the build stops without it.
COPY pyproject.toml README.md modules.yaml hatch_build.py LICENSE LICENSE-COMMONS-CLAUSE LICENSE.md LICENSING.md ./
COPY agentic_os ./agentic_os
COPY deploy/assets ./deploy/assets
# The hook fetches the Projects UI bundle from a release, which the control plane does not serve; skip it so
# the build needs no download besides the pinned git dependencies (set for this RUN only). (Dockerfile.projects keeps the fetch.)
# git is needed to resolve the git-pinned runtime-contracts dependency; install it for the build and
# purge it in the same layer so the runtime image ships without it. AGENTIC_OS_SKIP_UI_FETCH=1: the hook fetches the Projects UI
# bundle, which the control plane does not serve, so the build needs no download besides the pinned git dependencies (this RUN only).
# duckdb, and psycopg with Debian's libpq5 (its licence texts and security updates come with the package; the psycopg-binary wheel bundles its
# own copies): the drivers of MISSION_EVENT_BACKEND=duckdb and postgres.
# PIP_NO_CACHE_DIR also reaches the
# isolated build-environment pip that --no-cache-dir does not (it left /root/.cache/pip in the image).
RUN apt-get update && apt-get install -y --no-install-recommends git libpq5 \
 && AGENTIC_OS_SKIP_UI_FETCH=1 PIP_NO_CACHE_DIR=1 pip install --no-cache-dir '.[duckdb]' 'psycopg>=3.1' \
 && apt-get purge -y git && apt-get autoremove -y \
 && rm -rf /var/lib/apt/lists/* /var/log/apt /var/log/dpkg.log /var/log/alternatives.log /var/cache/ldconfig/aux-cache
# A shipped image is a packaged deployment: it refuses to start until AGENTIC_OS_PROFILE is set explicitly (agentic_os/mission/profile.py).
ENV AGENTIC_OS_PACKAGED=1
# Run unprivileged. The control plane writes only under /data (permissions plane) and
# /app/.agentic-os (the Context home when AGENTIC_OS_HOME is unset); both are created owned by
# the service user so a fresh named volume mounted at /data inherits that ownership. An existing
# root-owned /data volume from an earlier image must be chown'd to 10001 once before upgrading.
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin app \
 && mkdir -p /data /app/.agentic-os && chown app:app /data /app/.agentic-os
USER 10001:10001
EXPOSE 8080
# Same probe the Helm chart uses (GET /health on the http port); python is already in the image.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3)"]
CMD ["uvicorn", "agentic_os.control_plane:app", "--host", "0.0.0.0", "--port", "8080"]
