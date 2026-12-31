package main

import (
	"encoding/json"
	"net/url"
	"strings"
	"time"
)

var discoveryAPIFields = []string{"service", "operation"}
var discoveryEdgeFields = []string{"source_service", "source_operation", "target_service", "target_operation"}
var discoveryDiffCategories = []string{"new", "removed", "changed", "unregistered", "unobserved"}

func (scope *viewerScope) discovery(document string, query url.Values, timeFields []string) (string, error) {
	var upstream map[string]json.RawMessage
	if json.Unmarshal([]byte(document), &upstream) != nil || upstream == nil {
		return "", errScope
	}
	isDiff := len(timeFields) == 2
	timestamps := []string{"as_of"}
	if isDiff {
		timestamps = []string{"from", "to"}
	}
	result := make(map[string]any)
	for index, field := range timestamps {
		var timestamp string
		if json.Unmarshal(upstream[field], &timestamp) != nil {
			return "", errScope
		}
		actual, err := time.Parse(time.RFC3339, timestamp)
		requested, _ := time.Parse(time.RFC3339, query.Get(timeFields[index]))
		// Python datetime retains microseconds when parsing Viewer requests.
		if err != nil || !actual.Equal(requested.Truncate(time.Microsecond)) {
			return "", errScope
		}
		result[field] = query.Get(timeFields[index])
	}
	for collection, fields := range map[string][]string{"apis": discoveryAPIFields, "edges": discoveryEdgeFields} {
		if isDiff {
			filtered, err := scope.discoveryChanges(upstream[collection], fields)
			if err != nil {
				return "", err
			}
			result[collection] = filtered
		} else {
			filtered, err := scope.discoveryRows(upstream[collection], fields)
			if err != nil {
				return "", err
			}
			result[collection] = filtered
		}
	}
	encoded, err := json.Marshal(result)
	if err != nil {
		return "", errScope
	}
	return string(encoded), nil
}

func (scope *viewerScope) discoveryChanges(raw json.RawMessage, fields []string) (map[string][]map[string]string, error) {
	var changes map[string]json.RawMessage
	if json.Unmarshal(raw, &changes) != nil || len(changes) != len(discoveryDiffCategories) {
		return nil, errScope
	}
	filtered := make(map[string][]map[string]string, len(changes))
	for _, category := range discoveryDiffCategories {
		rows, err := scope.discoveryRows(changes[category], fields)
		if err != nil {
			return nil, err
		}
		filtered[category] = rows
	}
	return filtered, nil
}

func (scope *viewerScope) discoveryRows(raw json.RawMessage, fields []string) ([]map[string]string, error) {
	var rows []map[string]json.RawMessage
	if json.Unmarshal(raw, &rows) != nil || rows == nil {
		return nil, errScope
	}
	// Project identities only. Counts, histories, and arbitrary metadata
	// from the Viewer are omitted, even on rows owned by this grant.
	filtered := make([]map[string]string, 0)
	for _, row := range rows {
		identity := make(map[string]string, len(fields))
		allowed := true
		for _, field := range fields {
			var value string
			if json.Unmarshal(row[field], &value) != nil || strings.TrimSpace(value) == "" {
				return nil, errScope
			}
			identity[field] = value
			if strings.HasSuffix(field, "service") && !scope.allowsService(value) {
				allowed = false
			}
		}
		if allowed {
			filtered = append(filtered, identity)
		}
	}
	return filtered, nil
}
