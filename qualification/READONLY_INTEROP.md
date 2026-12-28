# Read-only interoperability on a synthetic desktop profile

The runnable example uses the existing packaged sidecar entry point, agent-only loopback port, project read registry, authority store and revocation. It runs in a temporary home with synthetic credentials. The host reads a visible project count through one selected transport. The client has no caller-selected host, query, capability or fallback. It checks the existing port-bound hello before sending a bearer on the same connection. The credential and project contents stay in the test process and sidecar.

Run in the isolated Proxmox test container with external networking disabled, using the existing kernel dependencies.

```sh
python -m pytest -q tests/test_readonly_gateway_interop.py
```

The positive example in `test_scoped_catalog_and_project_read_match_over_both_transports` uses the following two independent comparison arms. The fixture owns the credential and revokes it on teardown. Never retry a refused request through another arm.

```python
from qualification.readonly_gateway import project_count

via_mcp = project_count(store_app["agent_port"], reader, transport="mcp")
via_rest = project_count(store_app["agent_port"], reader, transport="rest")
assert via_mcp == via_rest
```

| Candidate | Host-side comparison | Remaining boundary |
|---|---|---|
| Freefall | Use the MCP arm for the equivalent read requested by a person. Discover `projects_list`, pass an empty JSON object, display the count. | [Pinned Freefall MCP module](https://github.com/walidboulanouar/freefall/blob/8fc22dd0255aebf05d1aa777dd2920ebdcdd472a/src/freefall/mcp/__init__.py) exposes a server. No evidence it can consume our server as a client. No screen, microphone, input or app permission is needed for the host comparison. |
| NVIDIA NOCA | Compare the MCP read to the native connector before considering any controller. | [NOCA agent MCP guide](https://github.com/NVIDIA/NOCA/blob/main/agent/docs/guides/mcp.md) describes a client registry on main. The v0.0.1 schema, isolation and direct tool restrictions remain unqualified. Standalone computer control is a different interface. |
| Hydra | The host can answer a fixed project-count question with the REST arm. The result is an integer, with no callback source, credential or caller-selected arguments. | [Code Mode host contract](https://github.com/perplexityai/hydra/blob/a428a0e3e7ec1391db21f8d946bb245d5b9bf402/crates/code-mode/HOST.md) requires host callbacks. No direct MCP support assumed. H0 remains open. No daemon, IPC bridge, script or evaluation. |
| n8n | The REST arm exercises `POST /api/agent-gateway/capabilities/projects.list/invoke` with `{}`. A host can minimize output to the count before any separately approved delivery. | No workflow receives an app bearer, reusable endpoint or raw records. Notification delivery, webhook trust, license review and comparison against the native connector remain separate gates. |

For NOCA registry review only, the upstream shape below uses a reserved invalid hostname and an unset header reference. It documents field mapping only. Do not place the desktop token in an agent environment. Any future remote path needs authenticated broker mediation and independently proven isolation first.

```yaml
servers:
  rails:
    summary: Read the synthetic project list.
    url: https://broker.invalid/api/agent-gateway/mcp-http
    headers_env:
      Authorization: UNSET_SYNTHETIC_HEADER
    tool_usage:
      projects_list: Read projects visible to this principal.
```

Neither successful HTTP responses nor equal counts establish third-party compatibility, a signed desktop build, OS permissions, business outcome verification or activation readiness. This example includes no upstream software, generated credentials in source, new gateway routes or licensing changes.
