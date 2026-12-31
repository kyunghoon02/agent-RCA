# Scoped remote MCP

Set `MCP_TRANSPORT=http`, `MCP_HTTP_AUTH_MODE=policy`, and
`MCP_HTTP_POLICY_FILE=/run/secrets/mcp-policy.json`. Leave
`MCP_HTTP_TOKENS_FILE` unset. Configure `MCP_HTTP_ADDR` and the exact
`MCP_HTTP_ORIGIN` as for legacy remote HTTP. Restart MCP to apply changes
or revoke credentials. Keep the policy file readable only by the MCP
process and administrators.

Example policy (replace each credential placeholder with a distinct secret;
each inbound MCP token must be 64 lowercase hexadecimal characters):

```json
{
  "version": 1,
  "grants": [
    {
      "token": "<team-a MCP token>",
      "viewer_origin": "https://viewer-a.example.test",
      "viewer_bearer_token": "<team-a Viewer bearer token>",
      "environment": "production",
      "cluster_id": "cluster-a",
      "namespace": "apps",
      "services": ["payments"],
      "tools": ["list_incidents", "get_incident", "get_incident_work", "get_discovery_graph"]
    },
    {
      "token": "<team-b MCP token>",
      "viewer_origin": "https://viewer-b.example.test",
      "viewer_bearer_token": "<team-b Viewer bearer token>",
      "environment": "staging",
      "cluster_id": "cluster-b",
      "namespace": "apps",
      "services": ["inventory"],
      "tools": ["get_recovery_verification", "search_incident_memory", "diff_discovery_graph"]
    }
  ]
}
```

Every grant requires a dedicated, trusted Viewer origin and credential.
Provision its storage or server-side data projection so **every response**
is limited to the grant's environment, cluster, namespace and services.
This includes incident evidence, contexts, reports, work, investigation, recovery history
and approved memory documents, which can contain references, free text or
counts from other services. Two DNS names or credentials routed to an
unrestricted Viewer do not satisfy this requirement. The existing Viewer
does not implement tenant filtering for these documents. HTTPS is required
for non-loopback Viewer origins.

Policy mode fixes the list namespace, verifies all incident summaries and
checks incident ownership before returning detail or fetching work, investigation,
or recovery. Grant `get_incident_investigation` to enable the stored
investigation view for a principal.
Graph-entity ownership requires explicit environment, cluster, namespace
and service fields in the source scope. For Kubernetes Service sources,
the dedicated Viewer establishes the environment and cluster. MCP verifies
`kind=Service`, namespace and name, and checks `cluster_id` when supplied.
A clusterless source must match the native Viewer v1 Service reference
shape. Other Kubernetes sources need
an authoritative service mapping from Viewer. List results expose only the
first page with a null cursor. Viewer must filter before pagination and
bind cursors to the authorized scope to support subsequent pages.

Each tool can be granted independently. The discovery tools require the
grant's exact environment, cluster and namespace. An optional service must
appear in the grant. MCP projects API identities for allowed services and
edge identities whose two services are allowed. Policy mode exposes those
identities, the requested times and the five Viewer diff categories.
Counts, history, and other Viewer metadata are omitted.

Legacy HTTP uses `MCP_HTTP_TOKENS_FILE` (with `MCP_HTTP_AUTH_MODE` unset or
set to `tokens`). Legacy HTTP callers share the configured Viewer's access.
Stdio continues to use `VIEWER_API_ORIGIN` and `VIEWER_BEARER_TOKEN`.
