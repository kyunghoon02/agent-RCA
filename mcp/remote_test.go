package main

import (
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

var (
	remoteTestTokenA = strings.Repeat("a1", 32)
	remoteTestTokenB = strings.Repeat("b2", 32)
)

func remoteTestConfig(t *testing.T, env map[string]string, contents string, viewerToken string) (remoteConfig, error) {
	t.Helper()
	if _, ok := env["MCP_HTTP_TOKENS_FILE"]; !ok {
		path := filepath.Join(t.TempDir(), "tokens")
		if err := os.WriteFile(path, []byte(contents), 0600); err != nil {
			t.Fatal(err)
		}
		env["MCP_HTTP_TOKENS_FILE"] = path
	}
	return loadRemoteConfig(func(key string) string { return env[key] }, viewerToken)
}

func TestRemoteConfig(t *testing.T) {
	config, err := remoteTestConfig(t, map[string]string{}, remoteTestTokenA+"\r\n"+remoteTestTokenB+"\r\n", testToken)
	if err != nil || config.addr != defaultRemoteAddr || config.origin != "http://"+defaultRemoteAddr || len(config.tokens) != 2 {
		t.Fatalf("unexpected loopback configuration: %v", err)
	}
	for _, test := range []struct {
		name   string
		env    map[string]string
		tokens string
		viewer string
	}{
		{"missing file", map[string]string{"MCP_HTTP_TOKENS_FILE": ""}, "", testToken},
		{"empty file", nil, "", testToken},
		{"weak token", nil, "short", testToken},
		{"duplicate", nil, remoteTestTokenA + "\n" + remoteTestTokenA, testToken},
		{"Viewer credential", nil, remoteTestTokenA, remoteTestTokenA},
		{"unsafe bind default", map[string]string{"MCP_HTTP_ADDR": "0.0.0.0:8090"}, remoteTestTokenA, testToken},
		{"public plain HTTP", map[string]string{"MCP_HTTP_ORIGIN": "http://mcp.example.test"}, remoteTestTokenA, testToken},
		{"origin credentials", map[string]string{"MCP_HTTP_ORIGIN": "https://" + remoteTestTokenA + "@mcp.example.test"}, remoteTestTokenA, testToken},
		{"origin with port delimiter", map[string]string{"MCP_HTTP_ORIGIN": "https://mcp.example.test:"}, remoteTestTokenA, testToken},
	} {
		t.Run(test.name, func(t *testing.T) {
			if test.env == nil {
				test.env = map[string]string{}
			}
			_, err := remoteTestConfig(t, test.env, test.tokens, test.viewer)
			if err == nil || strings.Contains(err.Error(), remoteTestTokenA) {
				t.Fatal("expected a redacted configuration error")
			}
		})
	}
}

func TestRemoteHTTPGuards(t *testing.T) {
	config, err := remoteTestConfig(t, map[string]string{"MCP_HTTP_ORIGIN": "https://mcp.example.test"},
		remoteTestTokenA+"\n"+remoteTestTokenB, testToken)
	if err != nil {
		t.Fatal(err)
	}
	handler := newRemoteHandler(config, nil)
	valid := []string{"Bearer " + remoteTestTokenA}
	for _, test := range []struct {
		name, method, target, host string
		origins, auth              []string
		want                       int
	}{
		{"missing auth", "POST", "/mcp", config.host, nil, nil, 401},
		{"wrong auth", "POST", "/mcp", config.host, nil, []string{"Bearer " + strings.Repeat("c3", 32)}, 401},
		{"Viewer auth", "POST", "/mcp", config.host, nil, []string{"Bearer " + testToken}, 401},
		{"duplicate auth", "POST", "/mcp", config.host, nil, append(valid, valid[0]), 401},
		{"wrong host", "POST", "/mcp", "mcp.example.test.attacker.test", nil, valid, 403},
		{"wrong origin", "POST", "/mcp", config.host, []string{"https://attacker.test"}, valid, 403},
		{"null origin", "POST", "/mcp", config.host, []string{"null"}, valid, 403},
		{"empty origin", "POST", "/mcp", config.host, []string{""}, valid, 403},
		{"duplicate origins", "POST", "/mcp", config.host, []string{config.origin, config.origin}, valid, 403},
		{"query auth", "POST", "/mcp?token=" + remoteTestTokenA, config.host, nil, nil, 404},
		{"wrong path", "POST", "/mcp/", config.host, nil, valid, 404},
		{"stateless GET", "GET", "/mcp", config.host, []string{config.origin}, valid, 405},
		{"stateless DELETE", "DELETE", "/mcp", config.host, nil, valid, 405},
	} {
		t.Run(test.name, func(t *testing.T) {
			request := httptest.NewRequest(test.method, test.target, nil)
			request.Host = test.host
			request.Header["Origin"] = test.origins
			request.Header["Authorization"] = test.auth
			// Forwarded values must not override the actual Host.
			request.Header.Set("X-Forwarded-Host", config.host)
			response := httptest.NewRecorder()
			handler.ServeHTTP(response, request)
			if response.Code != test.want || strings.Contains(response.Body.String(), remoteTestTokenA) {
				t.Fatalf("got HTTP %d, want %d", response.Code, test.want)
			}
			if test.want == 401 && response.Header().Get("WWW-Authenticate") != "Bearer" {
				t.Fatal("missing Bearer challenge")
			}
		})
	}
}

type remoteTestTransport struct {
	base  http.RoundTripper
	token string
}

func (transport remoteTestTransport) RoundTrip(request *http.Request) (*http.Response, error) {
	request = request.Clone(request.Context())
	request.Header.Set("Authorization", "Bearer "+transport.token)
	return transport.base.RoundTrip(request)
}

func TestRemoteSDK(t *testing.T) {
	const recoveryResponse = `{"status":"verified"}`
	entered := make(chan struct{}, remoteParallelism)
	release := make(chan struct{}, remoteParallelism)
	viewer := newTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+testToken {
			t.Error("Viewer received an unexpected credential")
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		switch r.URL.RequestURI() {
		case incidentsPath + "/" + testIncidentID + "/investigation":
			io.WriteString(w, `{"investigation":{"observations":[{"raw_ref":"`+testRawRef+`","attributes":{"sample":"private"},"evidence_id":"e-1"}]}}`)
			return
		case incidentsPath + "/" + testIncidentID + "/recovery":
			if r.Method != http.MethodGet {
				t.Errorf("Viewer recovery request method = %s, want GET", r.Method)
				w.WriteHeader(http.StatusMethodNotAllowed)
				return
			}
			io.WriteString(w, recoveryResponse)
			return
		case incidentsPath:
		default:
			t.Errorf("Viewer received an unexpected URI: %s", r.URL.RequestURI())
			w.WriteHeader(http.StatusNotFound)
			return
		}
		entered <- struct{}{}
		select {
		case <-release:
		case <-r.Context().Done():
			return
		}
		io.WriteString(w, `{"items":[],"next_cursor":null}`)
	})
	server, err := newServer(viewer)
	if err != nil {
		t.Fatal(err)
	}
	httpServer := httptest.NewUnstartedServer(nil)
	origin := "http://" + httpServer.Listener.Addr().String()
	config, err := remoteTestConfig(t, map[string]string{"MCP_HTTP_ORIGIN": origin}, remoteTestTokenA+"\n"+remoteTestTokenB, testToken)
	if err != nil {
		t.Fatal(err)
	}
	httpServer.Config.Handler = newRemoteHandler(config, server)
	httpServer.Start()
	t.Cleanup(httpServer.Close)
	client := &http.Client{
		Transport: remoteTestTransport{base: httpServer.Client().Transport, token: remoteTestTokenA},
		Timeout:   5 * time.Second,
	}
	endpoint := httpServer.URL + "/mcp"
	session := connect(t, &mcp.StreamableClientTransport{Endpoint: endpoint, HTTPClient: client})
	t.Cleanup(func() { session.Close() })
	defer close(release)

	tools, err := session.ListTools(t.Context(), nil)
	if err != nil {
		t.Fatal(err)
	}
	var names []string
	for _, tool := range tools.Tools {
		names = append(names, tool.Name)
		if tool.Annotations == nil || !tool.Annotations.ReadOnlyHint {
			t.Errorf("%s is not marked read-only", tool.Name)
		}
	}
	slices.Sort(names)
	wantNames := []string{
		"diff_discovery_graph", "get_discovery_graph", "get_incident", "get_incident_investigation", "get_incident_work",
		"get_recovery_verification", "list_incidents", "search_incident_memory",
	}
	if !slices.Equal(names, wantNames) {
		t.Fatalf("tools = %v, want %v", names, wantNames)
	}
	got, isError := call(t, session, "get_recovery_verification", map[string]any{"incident_id": testIncidentID})
	if isError || got != recoveryResponse {
		t.Fatalf("get_recovery_verification = %q, error %v", got, isError)
	}
	args := map[string]any{"incident_id": testIncidentID}
	got, isError = call(t, session, "get_incident_investigation", args)
	if isError || got != `{"investigation":{"observations":[{"evidence_id":"e-1"}]}}` {
		t.Fatalf("legacy investigation summary = %q, error %v", got, isError)
	}
	args["raw_ref"] = testRawRef
	got, isError = call(t, session, "get_incident_investigation", args)
	if !isError || got != errScope.Error() {
		t.Fatalf("legacy investigation detail = %q, error %v", got, isError)
	}

	results := make(chan error, remoteParallelism)
	for range remoteParallelism {
		go func() {
			result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: "list_incidents"})
			if err == nil && (result.IsError || len(result.Content) != 1 ||
				result.Content[0].(*mcp.TextContent).Text != `{"items":[],"next_cursor":null}`) {
				t.Error("unexpected MCP tool result")
			}
			results <- err
		}()
	}
	for range remoteParallelism {
		select {
		case <-entered:
		case <-time.After(4 * time.Second):
			t.Fatal("expected concurrent Viewer calls")
		}
	}
	otherClient := &http.Client{
		Transport: remoteTestTransport{base: httpServer.Client().Transport, token: remoteTestTokenB},
		Timeout:   5 * time.Second,
	}
	response, err := otherClient.Post(endpoint, "application/json", strings.NewReader("{}"))
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	if response.StatusCode != 429 {
		t.Fatalf("over concurrency limit: got HTTP %d, want 429", response.StatusCode)
	}
	for range remoteParallelism {
		release <- struct{}{}
	}
	for range remoteParallelism {
		if err := <-results; err != nil {
			t.Fatal(err)
		}
	}
}

func TestRemoteLimits(t *testing.T) {
	config, err := remoteTestConfig(t, map[string]string{}, remoteTestTokenA+"\n"+remoteTestTokenB, testToken)
	if err != nil {
		t.Fatal(err)
	}
	server, err := newServer(nil)
	if err != nil {
		t.Fatal(err)
	}
	handler := newRemoteHandler(config, server)
	send := func(token, body string) int {
		request := httptest.NewRequest("POST", config.origin+"/mcp", strings.NewReader(body))
		request.ContentLength = -1
		request.TransferEncoding = []string{"chunked"}
		request.Header.Set("Authorization", "Bearer "+token)
		request.Header.Set("Content-Type", "application/json")
		request.Header.Set("Accept", "application/json, text/event-stream")
		response := httptest.NewRecorder()
		handler.ServeHTTP(response, request)
		return response.Code
	}
	if got := send(remoteTestTokenB, strings.Repeat(" ", maxRequestBytes+1)); got != 413 {
		t.Fatalf("oversize chunked body: got HTTP %d, want 413", got)
	}
	if got := send(remoteTestTokenB, " \r\n[{}]"); got != 400 {
		t.Fatalf("batch: got HTTP %d, want 400", got)
	}
	for range remoteBurst {
		if got := send(remoteTestTokenA, "{"); got != 400 {
			t.Fatalf("within burst limit: got HTTP %d, want 400", got)
		}
	}
	if got := send(remoteTestTokenA, "{"); got != 429 {
		t.Fatalf("over token rate: got HTTP %d, want 429", got)
	}
	if got := send(remoteTestTokenB, "{"); got != 400 {
		t.Fatalf("other team member: got HTTP %d, want 400", got)
	}
}
