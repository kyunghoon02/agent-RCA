package main

import (
	"encoding/json"
	"slices"
)

type scopedIncident struct {
	ID     string `json:"incident_id"`
	Entity struct {
		Kind       string          `json:"kind"`
		Name       string          `json:"name"`
		ClusterID  json.RawMessage `json:"cluster_id"`
		Namespace  string          `json:"namespace"`
		APIVersion string          `json:"api_version"`
		UID        json.RawMessage `json:"uid"`
		Exists     *bool           `json:"exists"`
		Scope      json.RawMessage `json:"scope"`
	} `json:"source_entity"`
}

type incidentEntityScope struct {
	Environment string `json:"environment"`
	ClusterID   string `json:"cluster_id"`
	Namespace   string `json:"namespace"`
	Service     string `json:"service"`
}

func (scope *viewerScope) allowsService(service string) bool {
	return slices.Contains(scope.services, service)
}

func (scope *viewerScope) owns(incident scopedIncident) bool {
	if !incidentIDRegexp.MatchString(incident.ID) {
		return false
	}
	entity := incident.Entity
	if entity.Scope != nil {
		var owner incidentEntityScope
		return entity.Kind == "" && entity.ClusterID == nil && entity.Namespace == "" &&
			json.Unmarshal(entity.Scope, &owner) == nil && owner.Environment == scope.environment &&
			owner.ClusterID == scope.clusterID && owner.Namespace == scope.namespace &&
			scope.allowsService(owner.Service)
	}
	if entity.Kind != "Service" || entity.Namespace != scope.namespace || !scope.allowsService(entity.Name) {
		return false
	}
	if entity.ClusterID != nil {
		var cluster string
		return json.Unmarshal(entity.ClusterID, &cluster) == nil && cluster == scope.clusterID
	}
	// AlertNormalizer emits a v1 Service reference without cluster_id.
	// The dedicated Viewer establishes its environment and cluster.
	var uid *string
	return entity.APIVersion == "v1" && entity.Exists != nil && entity.UID != nil &&
		json.Unmarshal(entity.UID, &uid) == nil
}

func (scope *viewerScope) ownsIncident(document, id string) bool {
	var detail struct {
		Incident scopedIncident `json:"incident"`
	}
	return json.Unmarshal([]byte(document), &detail) == nil && detail.Incident.ID == id && scope.owns(detail.Incident)
}

func matchesIncidentID(document, id string) bool {
	var result struct {
		ID string `json:"incident_id"`
	}
	return json.Unmarshal([]byte(document), &result) == nil && result.ID == id
}

func (scope *viewerScope) incidentList(document string) (string, error) {
	var page struct {
		Version string            `json:"schema_version"`
		Items   []json.RawMessage `json:"items"`
	}
	if json.Unmarshal([]byte(document), &page) != nil || page.Version != "1.0.0" || page.Items == nil || len(page.Items) > 100 {
		return "", errScope
	}
	for _, item := range page.Items {
		var incident scopedIncident
		if json.Unmarshal(item, &incident) != nil || !scope.owns(incident) {
			return "", errScope
		}
	}
	// Viewer cursors encode a storage query position and are not bound to an
	// MCP principal. Policy mode intentionally exposes only the first page.
	result, err := json.Marshal(struct {
		Version string            `json:"schema_version"`
		Items   []json.RawMessage `json:"items"`
		Cursor  *string           `json:"next_cursor"`
	}{page.Version, page.Items, nil})
	if err != nil {
		return "", errScope
	}
	return string(result), nil
}
