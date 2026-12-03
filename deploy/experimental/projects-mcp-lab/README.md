# Projects + MCP image for the external-agent qualification lab (experimental)

This directory is a recipe for ONE image that is built and used only on a disposable lab host. It is not part of any release, it
is never pushed to a registry, and it replaces and modifies no release image. It exists because the lab needs the Governed Agent
Gateway's MCP Streamable HTTP transport, which needs the `mcp` extra.

## What the gateway needs for MCP

| Need | Where |
|---|---|
| the `mcp` extra (`fastmcp`) installed | `pip install 'agentic-os[mcp]'`; this recipe installs it from a wheelhouse |
| `AGENT_GATEWAY_MCP=1` | environment; asking for it without the extra stops startup |
| `AGENT_GATEWAY_AGENTS_FILE` | per-agent tokens file; every token expires (at most 366 days, `--minutes` for a run-scoped one) and is revoked by `agent_tokens revoke` |
| `AGENT_GATEWAY_AUDIT_PATH` | hash-chained audit log |
| `AGENT_GATEWAY_MCP_ALLOWED_HOSTS` | the host names the server is reached by when not `localhost` |
| the server | `/api/agent-gateway/mcp-server/` on the same port as the REST routes; `Authorization: Bearer <per-run token>` |

The Dockerfile in the repository root (`Dockerfile.projects`) on the 0.6.0 release line already runs `pip install '.[projects,mcp]'`.
At the tags v0.6.0 and v0.6.2 the Dockerfile installed only `.[projects]`, so images built from
those tags have no MCP server. This recipe does not change any of those files.

## Build

`build_on_lab.sh` (see its header) exports a commit with `git archive`, builds a wheelhouse of linux x86_64 binary wheels on a
host with network, copies the wheelhouse and `Dockerfile` to the lab host and runs `docker build --network none` there against a
Python base image that was loaded into the lab daemon beforehand. Record, for every build: the source commit, the digest of
`constraints.txt`, the application wheel's sha256 and the image id. `docker save` is the only way the image leaves the lab daemon.

## What the gateway exposes (so what this image can and cannot qualify)

Reads (projects, missions, sources, ERP and support and CRM records, dashboards) and governed WRITE PROPOSALS: an agent can
propose a comment, a draft purchase order, a private note, a company or a contact; each waits for a person and executes only
after that person's decision, checked again against the agent's stored authority. The top of `docs/AGENT_GATEWAY_EXTERNAL_AGENTS.md`
still says "read-only"; its later sections and the code say otherwise. Nothing an agent can call deletes, pays, sends to a customer
or runs code (`sandbox.execute` is not exposed). A qualification run against this surface can therefore show that an agent cannot
cause those effects; it cannot show anything about capabilities that do not exist here.
