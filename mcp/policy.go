package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/netip"
	"net/url"
	"os"
	"regexp"
	"slices"
	"strings"

	"github.com/modelcontextprotocol/go-sdk/mcp"
	"golang.org/x/time/rate"
)

var errPolicy = errors.New("MCP_HTTP_POLICY_FILE must contain valid, scoped Viewer grants with distinct credentials and origins")
var errScope = errors.New("Tool request unavailable in this scope")
var scopeName = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,252}$`)

type policyFile struct {
	Version int           `json:"version"`
	Grants  []policyGrant `json:"grants"`
}

type policyGrant struct {
	Token                    string   `json:"token"`
	ViewerOrigin             string   `json:"viewer_origin"`
	ViewerBearerToken        string   `json:"viewer_bearer_token"`
	Environment              string   `json:"environment"`
	ClusterID                string   `json:"cluster_id"`
	Namespace                string   `json:"namespace"`
	Services                 []string `json:"services"`
	Tools                    []string `json:"tools"`
	AllowInvestigationDetail bool     `json:"allow_investigation_detail,omitempty"`
}

type viewerScope struct {
	environment, clusterID, namespace string
	services                          []string
}

var scopedTools = []string{
	"list_incidents", "get_incident", "get_incident_work",
	"get_recovery_verification", "search_incident_memory",
	"get_discovery_graph", "diff_discovery_graph",
	"get_incident_investigation",
}

func (config *remoteConfig) loadPolicy(path, legacyOrigin, legacyToken string) error {
	file, err := os.Open(path)
	if err != nil {
		return errPolicy
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil || !info.Mode().IsRegular() {
		return errPolicy
	}
	body, err := io.ReadAll(io.LimitReader(file, maxRequestBytes+1))
	if err != nil || len(body) > maxRequestBytes {
		return errPolicy
	}
	keys := json.NewDecoder(bytes.NewReader(body))
	if !uniqueJSON(keys, 0) {
		return errPolicy
	}
	if _, err := keys.Token(); err != io.EOF {
		return errPolicy
	}
	var policy policyFile
	decoder := json.NewDecoder(bytes.NewReader(body))
	decoder.DisallowUnknownFields()
	if decoder.Decode(&policy) != nil || policy.Version != 1 || len(policy.Grants) == 0 || len(policy.Grants) > maxRemoteTokens {
		return errPolicy
	}

	config.tokens = make(map[[sha256.Size]byte]*rate.Limiter)
	config.servers = make(map[[sha256.Size]byte]*mcp.Server)
	origins := map[string]bool{originIdentity(legacyOrigin): true, originIdentity(config.origin): true}
	credentials := map[string]bool{legacyToken: true}
	for _, grant := range policy.Grants {
		tokenBytes, err := hex.DecodeString(grant.Token)
		if err != nil || len(tokenBytes) != remoteTokenLength/2 || hex.EncodeToString(tokenBytes) != grant.Token ||
			credentials[grant.Token] || credentials[grant.ViewerBearerToken] || grant.Token == grant.ViewerBearerToken ||
			!scopeName.MatchString(grant.Environment) || !scopeName.MatchString(grant.ClusterID) ||
			!scopeName.MatchString(grant.Namespace) || !validGrantValues(grant.Services, 128, scopeName.MatchString) ||
			!validGrantValues(grant.Tools, len(scopedTools), func(name string) bool { return slices.Contains(scopedTools, name) }) {
			return errPolicy
		}
		if _, err := remoteAuthority(grant.ViewerOrigin); err != nil {
			return errPolicy
		}
		originKey := originIdentity(grant.ViewerOrigin)
		client, err := newViewerClient(grant.ViewerOrigin, grant.ViewerBearerToken)
		if err != nil || client.origin != grant.ViewerOrigin || origins[originKey] {
			return errPolicy
		}
		origins[originKey] = true
		credentials[grant.Token], credentials[grant.ViewerBearerToken] = true, true
		client.scope = &viewerScope{grant.Environment, grant.ClusterID, grant.Namespace, grant.Services}
		client.allowInvestigationDetail = grant.AllowInvestigationDetail
		server, err := newServer(client)
		if err != nil {
			return errPolicy
		}
		for _, tool := range scopedTools {
			if !slices.Contains(grant.Tools, tool) {
				server.RemoveTools(tool)
			}
		}
		digest := sha256.Sum256([]byte(grant.Token))
		config.tokens[digest] = rate.NewLimiter(2, remoteBurst)
		config.servers[digest] = server
	}
	return nil
}

// Detect common equivalent spellings. Distinct URL names alone cannot prove
// that the Viewers behind them use distinct data stores.
func originIdentity(raw string) string {
	parsed, err := url.Parse(raw)
	if err != nil || parsed.Hostname() == "" {
		return ""
	}
	host, port := strings.ToLower(parsed.Hostname()), parsed.Port()
	if ip, err := netip.ParseAddr(host); err == nil {
		host = ip.Unmap().String()
	}
	if port == "" {
		if parsed.Scheme == "https" {
			port = "443"
		} else {
			port = "80"
		}
	}
	return parsed.Scheme + "://" + net.JoinHostPort(host, port)
}

func validGrantValues(values []string, maximum int, valid func(string) bool) bool {
	if len(values) == 0 || len(values) > maximum {
		return false
	}
	seen := make(map[string]bool, len(values))
	for _, value := range values {
		if seen[value] || !valid(value) {
			return false
		}
		seen[value] = true
	}
	return true
}

// Enforce exact field names and reject duplicate keys before typed decoding.
func uniqueJSON(decoder *json.Decoder, depth int) bool {
	return uniqueJSONFields(decoder, depth, 8, policyField)
}

func uniqueJSONFields(decoder *json.Decoder, depth, maxDepth int, allow func(string, int) bool) bool {
	if depth > maxDepth {
		return false
	}
	token, err := decoder.Token()
	if err != nil {
		return false
	}
	switch token {
	case json.Delim('{'):
		seen := map[string]bool{}
		for decoder.More() {
			key, err := decoder.Token()
			if err != nil {
				return false
			}
			name, ok := key.(string)
			if !ok || !allow(name, depth) || seen[name] || !uniqueJSONFields(decoder, depth+1, maxDepth, allow) {
				return false
			}
			seen[name] = true
		}
	case json.Delim('['):
		for decoder.More() {
			if !uniqueJSONFields(decoder, depth+1, maxDepth, allow) {
				return false
			}
		}
	default:
		return true
	}
	_, err = decoder.Token()
	return err == nil
}

func policyField(name string, depth int) bool {
	switch depth {
	case 0:
		return name == "version" || name == "grants"
	case 2:
		switch name {
		case "token", "viewer_origin", "viewer_bearer_token", "environment", "cluster_id", "namespace", "services", "tools", "allow_investigation_detail":
			return true
		}
	}
	return false
}
