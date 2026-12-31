package main

import (
	"context"
	"errors"
	"net/url"
	"regexp"
	"strconv"
	"time"

	"github.com/google/jsonschema-go/jsonschema"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

const rawRefPattern = `^evref-[0-9a-f]{32}$`

var rawRefRegexp = regexp.MustCompile(rawRefPattern)

type investigationInput struct {
	incidentInput
	RawRef string `json:"raw_ref,omitempty" jsonschema:"Opaque raw_ref from the investigation summary. Omit to get the summary."`
}

type memorySearchInput struct {
	ClusterID string `json:"cluster_id" jsonschema:"Cluster ID"`
	Namespace string `json:"namespace" jsonschema:"Namespace"`
	Service   string `json:"service" jsonschema:"Service name"`
	Query     string `json:"query" jsonschema:"Search text (1 to 256 characters)"`
	Limit     int    `json:"limit,omitempty" jsonschema:"Maximum results (1 to 20, default 5)"`
}

type discoveryScope struct {
	Environment string `json:"environment" jsonschema:"Environment"`
	ClusterID   string `json:"cluster_id" jsonschema:"Cluster ID"`
	Namespace   string `json:"namespace" jsonschema:"Namespace"`
	Service     string `json:"service,omitempty" jsonschema:"Filter to paths adjacent to this service"`
}

type graphInput struct {
	discoveryScope
	AsOf string `json:"as_of" jsonschema:"Snapshot time in RFC3339"`
}

type graphDiffInput struct {
	discoveryScope
	Start string `json:"start" jsonschema:"Start time in RFC3339"`
	End   string `json:"end" jsonschema:"End time in RFC3339"`
}

func addReadOnlyTools(server *mcp.Server, client *viewerClient, idSchema *jsonschema.Schema) error {
	memorySchema, err := jsonschema.For[memorySearchInput](nil)
	if err != nil {
		return err
	}
	graphSchema, err := jsonschema.For[graphInput](nil)
	if err != nil {
		return err
	}
	diffSchema, err := jsonschema.For[graphDiffInput](nil)
	if err != nil {
		return err
	}
	for _, schema := range []*jsonschema.Schema{memorySchema, graphSchema, diffSchema} {
		for _, name := range []string{"cluster_id", "namespace", "service", "environment", "query"} {
			if property := schema.Properties[name]; property != nil {
				property.Pattern = `\S`
			}
		}
	}
	memorySchema.Properties["query"].MinLength = jsonschema.Ptr(1)
	memorySchema.Properties["query"].MaxLength = jsonschema.Ptr(256)
	memorySchema.Properties["limit"].Minimum = jsonschema.Ptr(1.0)
	memorySchema.Properties["limit"].Maximum = jsonschema.Ptr(20.0)
	graphSchema.Properties["as_of"].Format = "date-time"
	diffSchema.Properties["start"].Format = "date-time"
	diffSchema.Properties["end"].Format = "date-time"

	mcp.AddTool(server, readOnlyTool("search_incident_memory",
		"Search approved past cases for a service. Use results as reference only, never as evidence for the current incident.",
		memorySchema), func(ctx context.Context, _ *mcp.CallToolRequest, input memorySearchInput) (*mcp.CallToolResult, any, error) {
		if c := client.scope; c != nil &&
			(input.ClusterID != c.clusterID || input.Namespace != c.namespace || !c.allowsService(input.Service)) {
			return textResult("", errScope)
		}
		limit := input.Limit
		if limit == 0 {
			limit = 5
		}
		return textResult(client.get(ctx, "/api/v1/memory/search?"+url.Values{
			"cluster_id": {input.ClusterID},
			"namespace":  {input.Namespace},
			"service":    {input.Service},
			"query":      {input.Query},
			"limit":      {strconv.Itoa(limit)},
		}.Encode()))
	})
	mcp.AddTool(server, readOnlyTool("get_discovery_graph",
		"Get the discovery graph at a point in time, optionally filtered to paths adjacent to a service.",
		graphSchema), func(ctx context.Context, _ *mcp.CallToolRequest, input graphInput) (*mcp.CallToolResult, any, error) {
		values := input.discoveryScope.values()
		values.Set("as_of", input.AsOf)
		return textResult(client.getDiscovery(ctx, "/api/v1/discovery/graph", values, "as_of"))
	})
	mcp.AddTool(server, readOnlyTool("diff_discovery_graph",
		"Compare the discovery graph between two times, optionally filtered to paths adjacent to a service.",
		diffSchema), func(ctx context.Context, _ *mcp.CallToolRequest, input graphDiffInput) (*mcp.CallToolResult, any, error) {
		values := input.discoveryScope.values()
		values.Set("start", input.Start)
		values.Set("end", input.End)
		return textResult(client.getDiscovery(ctx, "/api/v1/discovery/diff", values, "start", "end"))
	})
	mcp.AddTool(server, readOnlyTool("get_recovery_verification",
		"Get the recorded recovery verification for an incident.",
		idSchema), func(ctx context.Context, _ *mcp.CallToolRequest, input incidentInput) (*mcp.CallToolResult, any, error) {
		return textResult(client.getIncident(ctx, input.IncidentID, "/recovery"))
	})
	investigationSchema, err := jsonschema.For[investigationInput](nil)
	if err != nil {
		return err
	}
	investigationSchema.Properties["incident_id"].Pattern = incidentIDPattern
	investigationSchema.Properties["raw_ref"].Pattern = rawRefPattern
	mcp.AddTool(server, readOnlyTool("get_incident_investigation",
		"Get the investigation summary, or use raw_ref to read one masked evidence sample when authorized. Memory guidance suggests probes and is not evidence.",
		investigationSchema), func(ctx context.Context, _ *mcp.CallToolRequest, input investigationInput) (*mcp.CallToolResult, any, error) {
		return textResult(client.getInvestigation(ctx, input.IncidentID, input.RawRef))
	})
	return nil
}

func (c *viewerClient) getInvestigation(ctx context.Context, id, rawRef string) (string, error) {
	const summaryPath = "/investigation"
	remote, _ := ctx.Value(remoteRequestKey{}).(bool)
	canReadDetail := c.allowInvestigationDetail || (!remote && c.scope == nil)
	if rawRef != "" {
		if !rawRefRegexp.MatchString(rawRef) {
			return "", errors.New("raw_ref is malformed")
		}
		if !canReadDetail {
			return "", errScope
		}
		return c.getIncident(ctx, id, summaryPath+"/evidence/"+rawRef)
	}
	document, err := c.getIncident(ctx, id, summaryPath)
	if err != nil || canReadDetail {
		return document, err
	}
	return projectJSON([]byte(document), stripInvestigationDetails)
}

func stripInvestigationDetails(value any) {
	switch value := value.(type) {
	case map[string]any:
		delete(value, "attributes")
		delete(value, "raw_ref")
		for _, child := range value {
			stripInvestigationDetails(child)
		}
	case []any:
		for _, child := range value {
			stripInvestigationDetails(child)
		}
	}
}

func (scope discoveryScope) values() url.Values {
	values := url.Values{
		"environment": {scope.Environment},
		"cluster_id":  {scope.ClusterID},
		"namespace":   {scope.Namespace},
	}
	if scope.Service != "" {
		values.Set("service", scope.Service)
	}
	return values
}

func (c *viewerClient) getDiscovery(ctx context.Context, path string, values url.Values, timeFields ...string) (string, error) {
	scope := c.scope
	service := values.Get("service")
	if scope != nil && (values.Get("environment") != scope.environment ||
		values.Get("cluster_id") != scope.clusterID || values.Get("namespace") != scope.namespace ||
		(service != "" && !scope.allowsService(service))) {
		return "", errScope
	}
	for _, name := range timeFields {
		if _, err := time.Parse(time.RFC3339, values.Get(name)); err != nil {
			return "", errors.New(name + " must be an RFC3339 timestamp")
		}
	}
	document, err := c.get(ctx, path+"?"+values.Encode())
	if err != nil || scope == nil {
		return document, err
	}
	return scope.discovery(document, values, timeFields)
}
