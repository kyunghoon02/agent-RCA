package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode"
)

const (
	incidentsPath  = "/api/v1/incidents"
	requestTimeout = 30 * time.Second
	// The same limit as ViewerHTTPConfig.max_response_bytes.
	maxResponseBytes   = 8 << 20
	maxErrorBodyBytes  = 64 << 10
	maxErrorTextLength = 300
	minTokenLength     = 16

	incidentIDPattern = `^inc-[a-z0-9][a-z0-9-]{7,63}$`
)

var incidentIDRegexp = regexp.MustCompile(incidentIDPattern)

type listQuery struct {
	Statuses   []string
	Severities []string
	Namespace  string
	Search     string
	Limit      int
	Cursor     string
}

// viewerClient performs the GET requests defined by viewer_http.py. Its errors
// are safe to show: they never carry the origin or the bearer token.
type viewerClient struct {
	allowInvestigationDetail bool
	scope                    *viewerScope
	origin                   string
	token                    string
	http                     *http.Client
	maxResponseBytes         int64
}

func newViewerClient(rawOrigin, token string) (*viewerClient, error) {
	origin, err := parseOrigin(rawOrigin)
	if err != nil {
		return nil, err
	}
	if len(token) < minTokenLength {
		return nil, errors.New("VIEWER_BEARER_TOKEN must contain at least 16 characters")
	}
	for _, r := range token {
		if r <= ' ' || r > '~' {
			return nil, errors.New("VIEWER_BEARER_TOKEN must contain only visible ASCII characters")
		}
	}
	return &viewerClient{
		origin:           origin,
		token:            token,
		maxResponseBytes: maxResponseBytes,
		http: &http.Client{
			Timeout: requestTimeout,
			// A redirect could carry the token to another host.
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return http.ErrUseLastResponse
			},
			// Proxy stays unset so that HTTP_PROXY cannot receive the token.
			Transport: &http.Transport{
				DialContext:            (&net.Dialer{Timeout: 5 * time.Second}).DialContext,
				TLSHandshakeTimeout:    5 * time.Second,
				MaxResponseHeaderBytes: 64 << 10,
				MaxConnsPerHost:        4,
				IdleConnTimeout:        30 * time.Second,
				DisableCompression:     true,
			},
		},
	}, nil
}

func parseOrigin(raw string) (string, error) {
	// url.Parse errors quote the input, which may hold credentials.
	invalid := errors.New("VIEWER_API_ORIGIN must be an http(s) origin without credentials, path, query or fragment")
	parsed, err := url.Parse(raw)
	if err != nil ||
		(parsed.Scheme != "http" && parsed.Scheme != "https") ||
		parsed.Hostname() == "" ||
		parsed.User != nil ||
		(parsed.Path != "" && parsed.Path != "/") ||
		strings.ContainsAny(raw, "?#") {
		return "", invalid
	}
	if port := parsed.Port(); port != "" {
		if number, err := strconv.Atoi(port); err != nil || number < 1 || number > 65535 {
			return "", invalid
		}
	}
	return parsed.Scheme + "://" + parsed.Host, nil
}

func (c *viewerClient) listIncidents(ctx context.Context, query listQuery) (string, error) {
	if c.scope != nil {
		if query.Cursor != "" || (query.Namespace != "" && query.Namespace != c.scope.namespace) {
			return "", errScope
		}
		query.Namespace = c.scope.namespace
	}
	values := url.Values{}
	for _, status := range query.Statuses {
		values.Add("status", status)
	}
	for _, severity := range query.Severities {
		values.Add("severity", severity)
	}
	if query.Namespace != "" {
		values.Set("namespace", query.Namespace)
	}
	if query.Search != "" {
		values.Set("search", query.Search)
	}
	if query.Limit != 0 {
		values.Set("limit", strconv.Itoa(query.Limit))
	}
	if query.Cursor != "" {
		values.Set("cursor", query.Cursor)
	}
	target := incidentsPath
	if len(values) > 0 {
		target += "?" + values.Encode()
	}
	document, err := c.get(ctx, target)
	if c.scope != nil && err == nil {
		return c.scope.incidentList(document)
	}
	return document, err
}

func (c *viewerClient) incident(ctx context.Context, id string) (string, error) {
	return c.getIncident(ctx, id, "")
}

func (c *viewerClient) incidentWork(ctx context.Context, id string) (string, error) {
	return c.getIncident(ctx, id, "/work")
}

func (c *viewerClient) getIncident(ctx context.Context, id, suffix string) (string, error) {
	if !incidentIDRegexp.MatchString(id) {
		return "", errors.New("incident_id is malformed")
	}
	target := incidentsPath + "/" + id
	if c.scope == nil {
		return c.get(ctx, target+suffix)
	}
	ctx, cancel := context.WithTimeout(ctx, requestTimeout)
	defer cancel()
	document, err := c.get(ctx, target)
	if err != nil || !c.scope.ownsIncident(document, id) {
		return "", errScope
	}
	if suffix == "" {
		return document, nil
	}
	document, err = c.get(ctx, target+suffix)
	if err != nil || !matchesIncidentID(document, id) {
		return "", errScope
	}
	return document, nil
}

func (c *viewerClient) get(ctx context.Context, target string) (string, error) {
	document, err := c.fetch(ctx, target)
	if err != nil && c.scope != nil {
		return "", errScope
	}
	return document, err
}

func (c *viewerClient) fetch(ctx context.Context, target string) (string, error) {
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, c.origin+target, nil)
	if err != nil {
		return "", errors.New("Viewer API request could not be created")
	}
	request.Header.Set("Accept", "application/json")
	request.Header.Set("Authorization", "Bearer "+c.token)

	response, err := c.http.Do(request)
	if err != nil {
		return "", transportError(err)
	}
	defer response.Body.Close()

	if response.StatusCode != http.StatusOK {
		if c.scope != nil {
			return "", errScope
		}
		return "", c.statusError(response)
	}
	body, err := io.ReadAll(io.LimitReader(response.Body, c.maxResponseBytes+1))
	if err != nil {
		return "", transportError(err)
	}
	if int64(len(body)) > c.maxResponseBytes {
		return "", errors.New("Viewer API response exceeds the size limit")
	}
	if c.scope != nil && !uniqueJSONFields(json.NewDecoder(bytes.NewReader(body)), 0, 128, func(string, int) bool { return true }) {
		return "", errScope
	}
	return normalizeJSON(body)
}

func transportError(err error) error {
	var timeout net.Error
	switch {
	case errors.Is(err, context.Canceled):
		return errors.New("Viewer API request was cancelled")
	case errors.Is(err, context.DeadlineExceeded), errors.As(err, &timeout) && timeout.Timeout():
		return errors.New("Viewer API request timed out")
	default:
		return errors.New("Viewer API is unreachable")
	}
}

func (c *viewerClient) statusError(response *http.Response) error {
	switch status := response.StatusCode; {
	case status >= 300 && status < 400:
		return errors.New("Viewer API returned a redirect, which is not followed")
	case status == http.StatusBadRequest:
		return errors.New("Viewer API rejected the query" + c.invalidQueryDetail(response.Body))
	case status == http.StatusUnauthorized:
		return errors.New("Viewer API rejected the bearer token; check VIEWER_BEARER_TOKEN")
	case status == http.StatusNotFound && strings.HasPrefix(response.Request.URL.Path, incidentsPath):
		return errors.New("Incident was not found")
	case status == http.StatusRequestEntityTooLarge:
		return errors.New("Viewer API response exceeds the size limit")
	default:
		return errors.New("Viewer API returned HTTP " + strconv.Itoa(status))
	}
}

// invalidQueryDetail keeps the one upstream message a caller can act on, such
// as a cursor that does not match the filters.
func (c *viewerClient) invalidQueryDetail(body io.Reader) string {
	raw, err := io.ReadAll(io.LimitReader(body, maxErrorBodyBytes))
	if err != nil {
		return ""
	}
	var payload struct {
		Error struct {
			Code    string `json:"code"`
			Message string `json:"message"`
		} `json:"error"`
	}
	if json.Unmarshal(raw, &payload) != nil || payload.Error.Code != "INVALID_QUERY" || payload.Error.Message == "" {
		return ""
	}
	message := strings.ReplaceAll(payload.Error.Message, c.token, "[redacted]")
	message = strings.Map(func(r rune) rune {
		if unicode.IsControl(r) {
			return ' '
		}
		return r
	}, message)
	if runes := []rune(message); len(runes) > maxErrorTextLength {
		message = string(runes[:maxErrorTextLength]) + "..."
	}
	return ": " + message
}

// normalizeJSON requires a single JSON object and writes it back without the
// \uXXXX escapes of the Viewer API, which make non-ASCII text hard to read.
func normalizeJSON(body []byte) (string, error) {
	return projectJSON(body, nil)
}

func projectJSON(body []byte, project func(any)) (string, error) {
	invalid := errors.New("Viewer API returned an invalid JSON response")
	decoder := json.NewDecoder(bytes.NewReader(body))
	decoder.UseNumber()
	var document map[string]any
	if err := decoder.Decode(&document); err != nil || document == nil {
		return "", invalid
	}
	if _, err := decoder.Token(); err != io.EOF {
		return "", invalid
	}
	if project != nil {
		project(document)
	}
	var output bytes.Buffer
	encoder := json.NewEncoder(&output)
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode(document); err != nil {
		return "", invalid
	}
	return strings.TrimSuffix(output.String(), "\n"), nil
}
