CREATE TABLE active_investigations (
    incident_id TEXT PRIMARY KEY,
    environment TEXT NOT NULL,
    cluster_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    service TEXT NOT NULL,
    symptom TEXT NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    result JSONB NOT NULL CHECK (jsonb_typeof(result) = 'object')
);

CREATE INDEX active_investigations_scope_idx ON active_investigations (
    environment, cluster_id, namespace, service, symptom, recorded_at DESC
);
