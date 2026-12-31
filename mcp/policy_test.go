package main

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

func writePolicy(t *testing.T, body []byte) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "policy.json")
	if err := os.WriteFile(path, body, 0600); err != nil {
		t.Fatal(err)
	}
	return path
}

func encodePolicy(t *testing.T, grants ...policyGrant) []byte {
	t.Helper()
	body, err := json.Marshal(policyFile{Version: 1, Grants: grants})
	if err != nil {
		t.Fatal(err)
	}
	return body
}

func TestPolicyStartupFailsClosed(t *testing.T) {
	grant := policyGrant{remoteTestTokenA, "https://viewer-a.example.test", testToken,
		"prod", "cluster", "default", []string{"checkout"}, []string{"get_incident"}}
	valid := encodePolicy(t, grant)
	for _, test := range []struct {
		name      string
		body      []byte
		mode      string
		tokenFile string
	}{
		{"missing policy path", nil, "policy", ""},
		{"legacy fallback forbidden", valid, "policy", "legacy"},
		{"implicit policy mode forbidden", valid, "", ""},
		{"empty grants", []byte(`{"version":1,"grants":[]}`), "policy", ""},
		{"duplicate key", []byte(strings.Replace(string(valid), `"version":1`, `"version":0,"version":1`, 1)), "policy", ""},
		{"case alias", []byte(strings.Replace(string(valid), `"namespace"`, `"Namespace"`, 1)), "policy", ""},
		{"missing environment", []byte(strings.Replace(string(valid), `"environment":"prod",`, "", 1)), "policy", ""},
		{"wildcard service", []byte(strings.Replace(string(valid), `"checkout"`, `"*"`, 1)), "policy", ""},
		{"unsafe discovery", []byte(strings.Replace(string(valid), `"get_incident"`, `"get_discovery_graph"`, 1)), "policy", ""},
		{"duplicate grant", encodePolicy(t, grant, grant), "policy", ""},
	} {
		t.Run(test.name, func(t *testing.T) {
			env := map[string]string{"MCP_HTTP_AUTH_MODE": test.mode, "MCP_HTTP_TOKENS_FILE": test.tokenFile}
			if test.body != nil {
				env["MCP_HTTP_POLICY_FILE"] = writePolicy(t, test.body)
			}
			_, err := loadRemoteConfig(func(key string) string { return env[key] }, "")
			if err == nil || strings.Contains(err.Error(), grant.Token) || strings.Contains(err.Error(), grant.ViewerBearerToken) {
				t.Fatal("expected a redacted configuration error")
			}
		})
	}
}

func TestScopedPolicyWithSDK(t *testing.T) {
	type tenant struct {
		token, upstreamToken, service, environment, cluster, id string
		calls                                                   atomic.Int32
		poison                                                  atomic.Bool
	}
	tenants := []*tenant{
		{token: remoteTestTokenA, upstreamToken: "viewer-team-a-secret", service: "payments", environment: "prod", cluster: "cluster-a", id: "inc-aaaaaaaa"},
		{token: remoteTestTokenB, upstreamToken: "viewer-team-b-secret", service: "inventory", environment: "stage", cluster: "cluster-b", id: "inc-bbbbbbbb"},
	}
	const namespace = "shared"
	var grants []policyGrant
	for _, team := range tenants {
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			team.calls.Add(1)
			if r.Header.Get("Authorization") != "Bearer "+team.upstreamToken {
				t.Error("unexpected upstream credential")
				w.WriteHeader(http.StatusUnauthorized)
				return
			}
			q := r.URL.Query()
			summary := fmt.Sprintf(`{"incident_id":%q,"source_entity":{"scope":{"environment":%q,"cluster_id":%q,"namespace":%q,"service":%q}}}`,
				team.id, team.environment, team.cluster, namespace, team.service)
			if team.poison.Load() {
				summary = strings.Replace(summary, team.environment, "foreign-environment", 1)
			}
			switch r.URL.Path {
			case incidentsPath:
				if q.Get("namespace") != namespace || q.Get("cursor") != "" {
					t.Error("unsafe list query")
				}
				fmt.Fprintf(w, `{"schema_version":"1.0.0","items":[%s],"next_cursor":"foreign-cursor","foreign_count":200}`, summary)
			case incidentsPath + "/" + team.id:
				fmt.Fprintf(w, `{"incident":%s}`, summary)
			case incidentsPath + "/" + team.id + "/work", incidentsPath + "/" + team.id + "/recovery":
				fmt.Fprintf(w, `{"incident_id":%q,"marker":%q}`, team.id, team.service)
			case "/api/v1/memory/search":
				if q.Get("cluster_id") != team.cluster || q.Get("namespace") != namespace || q.Get("service") != team.service {
					t.Error("unsafe memory query")
				}
				fmt.Fprintf(w, `{"matches":[%q]}`, team.service)
			default:
				w.WriteHeader(http.StatusBadRequest)
				io.WriteString(w, `{"error":{"code":"INVALID_QUERY","message":"foreign details"}}`)
			}
		}))
		t.Cleanup(upstream.Close)
		tools := scopedTools
		if team == tenants[1] {
			tools = scopedTools[:len(scopedTools)-1]
		}
		grants = append(grants, policyGrant{team.token, upstream.URL, team.upstreamToken,
			team.environment, team.cluster, namespace, []string{team.service}, tools})
	}

	remote := httptest.NewUnstartedServer(nil)
	env := map[string]string{
		"MCP_HTTP_AUTH_MODE": "policy", "MCP_HTTP_POLICY_FILE": writePolicy(t, encodePolicy(t, grants...)),
		"MCP_HTTP_ORIGIN": "http://" + remote.Listener.Addr().String(),
	}
	config, err := loadRemoteConfig(func(key string) string { return env[key] }, "")
	if err != nil {
		t.Fatal(err)
	}
	remote.Config.Handler = newRemoteHandler(config, nil)
	remote.Start()
	t.Cleanup(remote.Close)

	for index, team := range tenants {
		config.tokens[sha256.Sum256([]byte(team.token))].SetBurst(30)
		config.tokens[sha256.Sum256([]byte(team.token))].SetLimit(10000)
		other := tenants[1-index]
		session := connect(t, &mcp.StreamableClientTransport{
			Endpoint:   remote.URL + "/mcp",
			HTTPClient: &http.Client{Transport: remoteTestTransport{base: remote.Client().Transport, token: team.token}, Timeout: 5 * time.Second},
		})
		t.Cleanup(func() { session.Close() })

		list, err := session.ListTools(t.Context(), nil)
		if err != nil || len(list.Tools) != len(grants[index].Tools) {
			t.Fatalf("unexpected tool list: %v", err)
		}
		before := team.calls.Load()
		for _, tool := range []string{"get_discovery_graph", "diff_discovery_graph"} {
			result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: tool})
			if err == nil && (result == nil || !result.IsError) {
				t.Fatalf("disabled tool %s succeeded", tool)
			}
		}
		if team.calls.Load() != before {
			t.Fatal("disabled graph tool contacted Viewer")
		}

		got, failed := call(t, session, "list_incidents", nil)
		if failed || !strings.Contains(got, team.id) || !strings.Contains(got, `"next_cursor":null`) ||
			strings.Contains(got, "foreign") || strings.Contains(got, other.id) {
			t.Fatalf("unexpected scoped list result: %q", got)
		}
		for _, tool := range []string{"get_incident", "get_incident_work", "get_recovery_verification"} {
			got, failed := call(t, session, tool, map[string]any{"incident_id": team.id})
			if failed || !strings.Contains(got, team.id) || strings.Contains(got, other.id) {
				t.Fatalf("%s did not return owned incident", tool)
			}
			got, failed = call(t, session, tool, map[string]any{"incident_id": other.id})
			if !failed || got != errScope.Error() {
				t.Fatalf("%s exposed a foreign lookup: %q", tool, got)
			}
		}
		got, failed = call(t, session, "list_incidents", map[string]any{"cursor": "external_cursor"})
		if !failed || got != errScope.Error() {
			t.Fatalf("foreign cursor was processed: %q", got)
		}
		before = team.calls.Load()
		memoryArgs := map[string]any{"cluster_id": other.cluster, "namespace": namespace, "service": other.service, "query": "example"}
		result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: "search_incident_memory", Arguments: memoryArgs})
		if (err == nil && (result == nil || !result.IsError)) || team.calls.Load() != before {
			t.Fatal("foreign memory query reached Viewer")
		}
		if index == 0 {
			memoryArgs["cluster_id"], memoryArgs["service"] = team.cluster, team.service
			got, failed = call(t, session, "search_incident_memory", memoryArgs)
			if failed || !strings.Contains(got, team.service) {
				t.Fatal("owned memory query failed")
			}
		}

		team.poison.Store(true)
		got, failed = call(t, session, "list_incidents", nil)
		if !failed || got != errScope.Error() {
			t.Fatalf("mismatched source environment leaked: %q", got)
		}
		before = team.calls.Load()
		got, failed = call(t, session, "get_incident_work", map[string]any{"incident_id": team.id})
		if !failed || got != errScope.Error() || team.calls.Load() != before+1 {
			t.Fatalf("work lookup skipped ownership verification: %q", got)
		}
	}
}
