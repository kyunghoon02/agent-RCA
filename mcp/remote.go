package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"log"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
	"golang.org/x/time/rate"
)

const (
	defaultRemoteAddr = "127.0.0.1:8090"
	maxRemoteTokens   = 128
	remoteTokenLength = 64 // 32 random bytes encoded as lowercase hex.
	remoteParallelism = 4
	remoteBurst       = 10
	remoteReadTimeout = 10 * time.Second
	remoteTimeout     = remoteReadTimeout + requestTimeout + 5*time.Second
)

type remoteConfig struct {
	addr    string
	origin  string
	host    string
	tokens  map[[sha256.Size]byte]*rate.Limiter
	servers map[[sha256.Size]byte]*mcp.Server
}

func loadRemoteConfig(getenv func(string) string, viewerToken string) (remoteConfig, error) {
	var config remoteConfig
	config.addr = getenv("MCP_HTTP_ADDR")
	if config.addr == "" {
		config.addr = defaultRemoteAddr
	}
	ip, port, err := net.SplitHostPort(config.addr)
	address, ipErr := netip.ParseAddr(ip)
	if err != nil || ipErr != nil || address.Zone() != "" || !validRemotePort(port) {
		return config, errors.New("MCP_HTTP_ADDR must be an IP address with a numeric port")
	}

	config.origin = getenv("MCP_HTTP_ORIGIN")
	if config.origin == "" && address.IsLoopback() {
		config.origin = "http://" + config.addr
	}
	config.host, err = remoteAuthority(config.origin)
	if err != nil {
		return config, errors.New("MCP_HTTP_ORIGIN " + err.Error())
	}
	tokenFile, policyPath := getenv("MCP_HTTP_TOKENS_FILE"), getenv("MCP_HTTP_POLICY_FILE")
	switch getenv("MCP_HTTP_AUTH_MODE") {
	case "policy":
		if policyPath == "" || tokenFile != "" {
			return config, errors.New("policy mode requires MCP_HTTP_POLICY_FILE only")
		}
		err = config.loadPolicy(policyPath, getenv("VIEWER_API_ORIGIN"), viewerToken)
		return config, err
	case "", "tokens":
		if policyPath != "" {
			return config, errors.New("MCP_HTTP_POLICY_FILE requires MCP_HTTP_AUTH_MODE=policy")
		}
	default:
		return config, errors.New("MCP_HTTP_AUTH_MODE must be tokens or policy")
	}
	config.tokens, err = loadRemoteTokens(tokenFile, viewerToken)
	return config, err
}

func remoteAuthority(raw string) (string, error) {
	origin, err := parseOrigin(raw)
	invalidOrigin := errors.New("must be an exact HTTPS origin or a loopback HTTP origin, without a trailing slash")
	if err != nil || origin != raw {
		return "", invalidOrigin
	}
	parsed, _ := url.Parse(origin) // parseOrigin already validated URL syntax.
	hostname := parsed.Hostname()
	port := parsed.Port()
	hostIP, ipErr := netip.ParseAddr(hostname)
	ipHost := ipErr == nil && hostIP.Zone() == ""
	authority := hostname
	if ipHost && hostIP.Is6() {
		authority = "[" + hostname + "]"
	}
	if port != "" {
		authority += ":" + port
	}
	if parsed.Host != authority || (port != "" && !validRemotePort(port)) ||
		(!ipHost && (len(hostname) > 253 || !remoteDNSName.MatchString(hostname))) ||
		(parsed.Scheme == "http" && hostname != "localhost" && (!ipHost || !hostIP.IsLoopback())) {
		return "", invalidOrigin
	}
	return authority, nil
}

var remoteDNSName = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$`)

func validRemotePort(port string) bool {
	number, err := strconv.Atoi(port)
	return err == nil && number > 0 && number <= 65535 && strconv.Itoa(number) == port
}

func loadRemoteTokens(path, viewerToken string) (map[[sha256.Size]byte]*rate.Limiter, error) {
	file, err := os.Open(path)
	if err != nil {
		return nil, errors.New("MCP_HTTP_TOKENS_FILE must name a readable token file")
	}
	defer file.Close()
	const maxFileBytes = maxRemoteTokens * (remoteTokenLength + 2)
	info, err := file.Stat()
	if err != nil || !info.Mode().IsRegular() {
		return nil, errors.New("MCP_HTTP_TOKENS_FILE must name a regular file")
	}
	body, err := io.ReadAll(io.LimitReader(file, maxFileBytes+1))
	if err != nil || len(body) > maxFileBytes {
		return nil, errors.New("MCP_HTTP_TOKENS_FILE could not be read within its size limit")
	}
	contents := strings.TrimSuffix(strings.ReplaceAll(string(body), "\r\n", "\n"), "\n")
	lines := strings.Split(contents, "\n")
	invalid := errors.New("MCP_HTTP_TOKENS_FILE must contain 1 to 128 unique 64-character lowercase hex tokens distinct from VIEWER_BEARER_TOKEN")
	if len(lines) > maxRemoteTokens {
		return nil, invalid
	}
	tokens := make(map[[sha256.Size]byte]*rate.Limiter, len(lines))
	for _, token := range lines {
		if len(token) != remoteTokenLength || strings.ToLower(token) != token || token == viewerToken {
			return nil, invalid
		}
		if _, err := hex.DecodeString(token); err != nil {
			return nil, invalid
		}
		digest := sha256.Sum256([]byte(token))
		if tokens[digest] != nil {
			return nil, invalid
		}
		tokens[digest] = rate.NewLimiter(2, remoteBurst)
	}
	return tokens, nil
}

func serveRemote(ctx context.Context, config remoteConfig, server *mcp.Server) error {
	httpServer := &http.Server{
		Addr:              config.addr,
		Handler:           newRemoteHandler(config, server),
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       remoteReadTimeout,
		WriteTimeout:      remoteTimeout,
		IdleTimeout:       30 * time.Second,
		MaxHeaderBytes:    8 << 10,
		ErrorLog:          log.New(io.Discard, "", 0),
	}
	stop := context.AfterFunc(ctx, func() { _ = httpServer.Close() })
	defer stop()
	err := httpServer.ListenAndServe()
	if errors.Is(err, http.ErrServerClosed) {
		return nil
	}
	return err
}

type remoteServerKey struct{}
type remoteRequestKey struct{}

func newRemoteHandler(config remoteConfig, server *mcp.Server) http.Handler {
	stream := mcp.NewStreamableHTTPHandler(func(r *http.Request) *mcp.Server {
		if config.servers != nil {
			selected, _ := r.Context().Value(remoteServerKey{}).(*mcp.Server)
			return selected
		}
		return server
	},
		&mcp.StreamableHTTPOptions{
			Stateless: true, JSONResponse: true,
			MaxRequestBodyBytes:          maxRequestBytes,
			PropagateRequestCancellation: true,
			// The exact Host check below also covers reverse proxies on loopback.
			DisableLocalhostProtection: true,
		})
	inFlight := make(chan struct{}, remoteParallelism)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		if r.URL.Path != "/mcp" || r.URL.RawPath != "" || r.URL.RawQuery != "" || r.URL.ForceQuery {
			http.NotFound(w, r)
			return
		}
		origins := r.Header.Values("Origin")
		if r.Host != config.host || len(origins) > 1 || (len(origins) == 1 && origins[0] != config.origin) {
			http.Error(w, "Forbidden", http.StatusForbidden)
			return
		}
		authorization := r.Header.Values("Authorization")
		var digest [sha256.Size]byte
		var limiter *rate.Limiter
		if len(authorization) == 1 {
			scheme, token, _ := strings.Cut(authorization[0], " ")
			if strings.EqualFold(scheme, "Bearer") && len(token) == remoteTokenLength {
				digest = sha256.Sum256([]byte(token))
				limiter = config.tokens[digest]
			}
		}
		if limiter == nil {
			w.Header().Set("WWW-Authenticate", "Bearer")
			http.Error(w, "Unauthorized", http.StatusUnauthorized)
			return
		}
		if r.Method != http.MethodPost {
			w.Header().Set("Allow", http.MethodPost)
			http.Error(w, "Method Not Allowed", http.StatusMethodNotAllowed)
			return
		}
		select {
		case inFlight <- struct{}{}:
			defer func() { <-inFlight }()
		default:
			http.Error(w, "Too Many Requests", http.StatusTooManyRequests)
			return
		}
		if !limiter.Allow() {
			w.Header().Set("Retry-After", "1")
			http.Error(w, "Too Many Requests", http.StatusTooManyRequests)
			return
		}
		body := http.MaxBytesReader(w, r.Body, maxRequestBytes)
		defer body.Close()
		payload, err := io.ReadAll(body)
		if err != nil {
			var tooLarge *http.MaxBytesError
			if errors.As(err, &tooLarge) {
				http.Error(w, "Request Entity Too Large", http.StatusRequestEntityTooLarge)
			} else {
				http.Error(w, "Invalid request body", http.StatusBadRequest)
			}
			return
		}
		// Older protocol versions allow multiple calls in a single HTTP request.
		if bytes.HasPrefix(bytes.TrimLeft(payload, " \t\r\n"), []byte("[")) {
			http.Error(w, "JSON-RPC batching is disabled", http.StatusBadRequest)
			return
		}
		r.Body = io.NopCloser(bytes.NewReader(payload))
		// The SDK and Viewer client do not need the team's credential.
		r.Header.Del("Authorization")
		r = r.WithContext(context.WithValue(r.Context(), remoteRequestKey{}, true))
		if config.servers != nil {
			selected := config.servers[digest]
			if selected == nil {
				http.Error(w, "Forbidden", http.StatusForbidden)
				return
			}
			r = r.WithContext(context.WithValue(r.Context(), remoteServerKey{}, selected))
		}
		stream.ServeHTTP(w, r)
	})
}
