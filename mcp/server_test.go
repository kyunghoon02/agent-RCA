package main

import (
	"bytes"
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

const (
	testToken      = "test-token-test-token"
	testIncidentID = "inc-test-00000001"
	runServerEnv   = "AGENT_RCA_MCP_TEST_RUN_SERVER"
)

// TestMain lets the test binary act as the real server process over stdio.
func TestMain(m *testing.M) {
	if os.Getenv(runServerEnv) == "1" {
		os.Exit(run())
	}
	os.Exit(m.Run())
}

func serverCommand(origin, token string) *exec.Cmd {
	command := exec.Command(os.Args[0])
	command.Env = append(os.Environ(),
		runServerEnv+"=1", "VIEWER_API_ORIGIN="+origin, "VIEWER_BEARER_TOKEN="+token)
	return command
}

func connect(t *testing.T, transport mcp.Transport) *mcp.ClientSession {
	t.Helper()
	client := mcp.NewClient(&mcp.Implementation{Name: "test", Version: "0"}, nil)
	session, err := client.Connect(t.Context(), transport, nil)
	if err != nil {
		t.Fatal(err)
	}
	return session
}

func connectInMemory(t *testing.T, client *viewerClient) *mcp.ClientSession {
	t.Helper()
	server, err := newServer(client)
	if err != nil {
		t.Fatal(err)
	}
	clientTransport, serverTransport := mcp.NewInMemoryTransports()
	if _, err := server.Connect(t.Context(), serverTransport, nil); err != nil {
		t.Fatal(err)
	}
	session := connect(t, clientTransport)
	t.Cleanup(func() { session.Close() })
	return session
}

func newTestClient(t *testing.T, handler http.HandlerFunc) *viewerClient {
	t.Helper()
	upstream := httptest.NewServer(handler)
	t.Cleanup(upstream.Close)
	client, err := newViewerClient(upstream.URL, testToken)
	if err != nil {
		t.Fatal(err)
	}
	return client
}

func call(t *testing.T, session *mcp.ClientSession, tool string, arguments map[string]any) (string, bool) {
	t.Helper()
	result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: tool, Arguments: arguments})
	if err != nil {
		t.Fatalf("%s: %v", tool, err)
	}
	if len(result.Content) != 1 {
		t.Fatalf("%s returned %d content items", tool, len(result.Content))
	}
	return result.Content[0].(*mcp.TextContent).Text, result.IsError
}

func TestStdioServerCallsViewerAPI(t *testing.T) {
	var lastRequest atomic.Value
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet || r.Header.Get("Authorization") != "Bearer "+testToken {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		lastRequest.Store(r.URL.RequestURI())
		io.WriteString(w, `{"text":"\ud55c\uae00 <b>","value":1.0}`)
	}))
	defer upstream.Close()

	command := serverCommand(upstream.URL, testToken)
	var stderr bytes.Buffer
	command.Stderr = &stderr
	session := connect(t, &mcp.CommandTransport{Command: command})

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
	if want := []string{"get_incident", "get_incident_work", "list_incidents"}; !slices.Equal(names, want) {
		t.Fatalf("tools = %v, want %v", names, want)
	}

	for _, test := range []struct {
		tool      string
		arguments map[string]any
		want      string
	}{
		{"list_incidents", nil, "/api/v1/incidents"},
		{"list_incidents", map[string]any{"namespace": nil, "search": nil, "cursor": nil}, "/api/v1/incidents"},
		{"list_incidents", map[string]any{
			"statuses": []string{"REPORTED", "PARTIAL"}, "severities": []string{"critical"},
			"namespace": "app", "search": "a&limit=1", "limit": 5, "cursor": "abc_-1",
		}, "/api/v1/incidents?cursor=abc_-1&limit=5&namespace=app&search=a%26limit%3D1&severity=critical&status=REPORTED&status=PARTIAL"},
		{"get_incident", map[string]any{"incident_id": testIncidentID}, "/api/v1/incidents/" + testIncidentID},
		{"get_incident_work", map[string]any{"incident_id": testIncidentID}, "/api/v1/incidents/" + testIncidentID + "/work"},
	} {
		text, isError := call(t, session, test.tool, test.arguments)
		if isError || text != `{"text":"한글 <b>","value":1.0}` {
			t.Errorf("%s = %q, error %v", test.tool, text, isError)
		}
		if got := lastRequest.Load(); got != test.want {
			t.Errorf("%s requested %v, want %s", test.tool, got, test.want)
		}
	}

	// Close fails if the server does not exit cleanly when stdin closes.
	if err := session.Close(); err != nil {
		t.Errorf("close: %v", err)
	}
	if stderr.Len() != 0 {
		t.Errorf("unexpected stderr: %s", &stderr)
	}
}

func TestInvalidArgumentsNeverReachViewerAPI(t *testing.T) {
	var requests atomic.Int32
	session := connectInMemory(t, newTestClient(t, func(http.ResponseWriter, *http.Request) { requests.Add(1) }))

	for _, test := range []struct {
		tool      string
		arguments map[string]any
	}{
		{"get_incident", map[string]any{}},
		{"get_incident", map[string]any{"incident_id": "../healthz"}},
		{"get_incident", map[string]any{"incident_id": testIncidentID + "/work"}},
		{"get_incident", map[string]any{"incident_id": testIncidentID + "\n"}},
		{"get_incident_work", map[string]any{"incident_id": "inc-short"}},
		{"get_incident_work", map[string]any{"incident_id": "inc-" + strings.Repeat("a", 65)}},
		{"list_incidents", map[string]any{"statuses": []string{"UNKNOWN"}}},
		{"list_incidents", map[string]any{"severities": []string{"info", "info"}}},
		{"list_incidents", map[string]any{"limit": 0}},
		{"list_incidents", map[string]any{"limit": 101}},
		{"list_incidents", map[string]any{"search": "  "}},
		{"list_incidents", map[string]any{"search": strings.Repeat("a", 101)}},
		{"list_incidents", map[string]any{"cursor": "a b"}},
		{"list_incidents", map[string]any{"offset": 1}},
	} {
		if text, isError := call(t, session, test.tool, test.arguments); !isError {
			t.Errorf("%s accepted %v: %s", test.tool, test.arguments, text)
		}
	}
	if got := requests.Load(); got != 0 {
		t.Errorf("Viewer API received %d requests", got)
	}
}

func TestUpstreamFailures(t *testing.T) {
	respond := func(status int, body string) http.HandlerFunc {
		return func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(status)
			io.WriteString(w, body)
		}
	}
	leak := "internal detail " + testToken
	for name, test := range map[string]struct {
		handler http.HandlerFunc
		want    string
	}{
		"invalid query": {
			respond(400, `{"error":{"code":"INVALID_QUERY","message":"cursor does not match `+testToken+`"}}`),
			"Viewer API rejected the query: cursor does not match [redacted]",
		},
		"unknown 400":    {respond(400, leak), "Viewer API rejected the query"},
		"unauthorized":   {respond(401, leak), "Viewer API rejected the bearer token; check VIEWER_BEARER_TOKEN"},
		"not found":      {respond(404, leak), "Incident was not found"},
		"too large":      {respond(413, leak), "Viewer API response exceeds the size limit"},
		"server error":   {respond(500, leak), "Viewer API returned HTTP 500"},
		"not JSON":       {respond(200, leak), "Viewer API returned an invalid JSON response"},
		"not an object":  {respond(200, `null`), "Viewer API returned an invalid JSON response"},
		"trailing data":  {respond(200, `{} {}`), "Viewer API returned an invalid JSON response"},
		"over the limit": {respond(200, `{"a":"`+strings.Repeat("a", 2048)+`"}`), "Viewer API response exceeds the size limit"},
		"timeout": {func(_ http.ResponseWriter, r *http.Request) {
			select {
			case <-r.Context().Done():
			case <-time.After(5 * time.Second):
			}
		}, "Viewer API request timed out"},
	} {
		t.Run(name, func(t *testing.T) {
			client := newTestClient(t, test.handler)
			client.maxResponseBytes = 1024
			client.http.Timeout = 300 * time.Millisecond
			text, isError := call(t, connectInMemory(t, client), "get_incident", map[string]any{"incident_id": testIncidentID})
			if !isError || text != test.want {
				t.Errorf("got %q (error %v), want %q", text, isError, test.want)
			}
		})
	}
}

func TestRedirectIsNotFollowed(t *testing.T) {
	var followed atomic.Bool
	target := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { followed.Store(true) }))
	defer target.Close()
	client := newTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, target.URL, http.StatusFound)
	})

	_, err := client.incident(t.Context(), testIncidentID)
	if err == nil || err.Error() != "Viewer API returned a redirect, which is not followed" {
		t.Errorf("err = %v", err)
	}
	if followed.Load() {
		t.Error("redirect target was requested")
	}
}

func TestUnreachableErrorHidesOrigin(t *testing.T) {
	upstream := httptest.NewServer(nil)
	upstream.Close()
	client, err := newViewerClient(upstream.URL, testToken)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := client.incident(t.Context(), testIncidentID); err == nil || err.Error() != "Viewer API is unreachable" {
		t.Errorf("err = %v", err)
	}
}

func TestInvalidConfigurationExitsWithoutLeaking(t *testing.T) {
	const secret = "secret-value"
	for name, test := range map[string]struct{ origin, token string }{
		"empty origin":    {"", testToken},
		"scheme":          {"file:///" + secret, testToken},
		"credentials":     {"http://user:" + secret + "@viewer-api:8080", testToken},
		"unparsable":      {"http://user:" + secret + "%zz@viewer-api", testToken},
		"path":            {"http://viewer-api:8080/" + secret, testToken},
		"query":           {"http://viewer-api:8080?" + secret, testToken},
		"port":            {"http://viewer-api:99999", testToken},
		"short token":     {"http://viewer-api:8080", secret},
		"multiline token": {"http://viewer-api:8080", secret + "\r\nX-Injected: 1"},
	} {
		t.Run(name, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
			defer cancel()
			command := serverCommand(test.origin, test.token)
			var stdout, stderr bytes.Buffer
			command.Stdout, command.Stderr = &stdout, &stderr
			if err := command.Start(); err != nil {
				t.Fatal(err)
			}
			stop := context.AfterFunc(ctx, func() { command.Process.Kill() })
			defer stop()
			command.Wait()
			if code := command.ProcessState.ExitCode(); code != 2 {
				t.Errorf("exit code = %d, want 2", code)
			}
			if stdout.Len() != 0 || stderr.Len() == 0 || strings.Contains(stderr.String(), secret) {
				t.Errorf("stdout %q, stderr %q", &stdout, &stderr)
			}
		})
	}
}
