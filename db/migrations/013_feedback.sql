CREATE TABLE incident_feedback_revisions (
    incident_id TEXT NOT NULL REFERENCES incidents (incident_id) ON DELETE RESTRICT,
    revision INTEGER NOT NULL CHECK (revision > 0),
    report_id TEXT NOT NULL REFERENCES rca_reports (report_id) ON DELETE RESTRICT,
    cluster_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    source_service TEXT NOT NULL,
    alert_name TEXT NOT NULL,
    symptom TEXT NOT NULL,
    method TEXT NOT NULL,
    occurred_at TIMESTAMPTZ NOT NULL,
    reviewed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    baseline_ranks JSONB NOT NULL,
    confirmed_service TEXT,
    actor TEXT NOT NULL CHECK (length(btrim(actor)) > 0),
    reason TEXT NOT NULL CHECK (length(btrim(reason)) > 0),
    PRIMARY KEY (incident_id, revision),
    CHECK (occurred_at <= reviewed_at),
    CHECK (confirmed_service IS NULL OR length(btrim(confirmed_service)) > 0)
);

CREATE INDEX incident_feedback_scope_idx ON incident_feedback_revisions
    (cluster_id, namespace, source_service, alert_name, symptom, method, occurred_at DESC);
