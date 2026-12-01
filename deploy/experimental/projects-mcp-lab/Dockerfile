# EXPERIMENTAL. NOT A RELEASE IMAGE. Never push this image to a registry; never tag it with a release tag.
#
# What it is: the Projects API with the `mcp` extra (the Governed Agent Gateway's MCP Streamable HTTP server), built for the
# external-agent qualification lab, from a wheelhouse made on a host with network access, installed WITHOUT network.
# It does not replace or modify any release image; it shares no tag or repository with one.
#
# Build (on the lab host's own Docker daemon, never a shared one): see build_on_lab.sh and README.md. In short:
#   docker build --network none -f Dockerfile \
#       --build-arg PYTHON_BASE=<python:3.12-slim by digest, linux/amd64, loaded into the lab daemon> \
#       --build-arg SOURCE_COMMIT=<full commit sha> -t rails-projects-mcp-lab:exp-<first 12 of the commit> <dir containing wheelhouse/>
#
# Run (lab): the image listens on 18101 inside a private docker network. The recording tap, not this container, is what is
# published to the sandboxes. Operator gate on, so an agent token reaches only /api/agent-gateway/**:
#   docker run -d --name rails-gw --network rails-lab --user 10001:10001 --read-only --tmpfs /tmp --cap-drop ALL \
#     --security-opt no-new-privileges -v rails-gw-state:/state \
#     -e AGENTIC_OS_PROFILE=production -e AGENTIC_OS_LOCAL_CAPABILITY=off -e PROJECTS_OPERATOR_GATE=1 -e AGENT_GATEWAY_MCP=1 \
#     -e AGENT_GATEWAY_MCP_ALLOWED_HOSTS=<the host names the tap is reached by> ... (the rest of the environment is set by the controller)
ARG PYTHON_BASE=python:3.12-slim
FROM ${PYTHON_BASE}
ARG SOURCE_COMMIT=unknown
LABEL org.opencontainers.image.title="rails-projects-mcp-lab (EXPERIMENTAL, not a release image)" \
      org.opencontainers.image.revision="${SOURCE_COMMIT}" \
      io.redevops.experimental="true" \
      io.redevops.purpose="external-agent qualification lab; never push; never replaces a release image"
WORKDIR /app
# The wheelhouse is a build-context directory: every dependency (linux x86_64 binary wheels only, and pure-python wheels) at the
# exact versions the controller's own runs used. It is bind-mounted for the one install step so it does not stay in a layer.
RUN --mount=type=bind,source=wheelhouse,target=/wheelhouse \
    PIP_NO_CACHE_DIR=1 pip install --no-index --no-deps /wheelhouse/*.whl \
    && pip check \
    && pip list --format=freeze > /app/pip-freeze.txt
ENV AGENTIC_OS_PACKAGED=1 PROJECTS_HOST=0.0.0.0 PROJECTS_PORT=18101
# The service user owns /state (authority, replay and write stores) and nothing else.
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin app \
    && mkdir -m 0700 /state && chown 10001:10001 /state
USER 10001:10001
EXPOSE 18101
# A TCP connect only: with the operator gate on, every HTTP route (including /) answers 401 to an unauthenticated caller.
HEALTHCHECK --interval=15s --timeout=3s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import os,socket; socket.create_connection(('127.0.0.1', int(os.environ.get('PROJECTS_PORT','18101'))), 2).close()"]
CMD ["agentic-os-projects"]
