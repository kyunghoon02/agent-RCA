CREATE TABLE discovery_batches (
    environment TEXT NOT NULL,
    cluster_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    batch_id UUID NOT NULL,
    observed_at TIMESTAMPTZ NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('observed', 'declared')),
    body JSONB NOT NULL,
    PRIMARY KEY (environment, cluster_id, namespace, batch_id)
);

CREATE INDEX discovery_batches_timeline
    ON discovery_batches (environment, cluster_id, namespace, observed_at, batch_id);

CREATE TABLE discovery_incident_selections (
    incident_id TEXT NOT NULL REFERENCES incidents(incident_id) ON DELETE CASCADE,
    environment TEXT NOT NULL,
    cluster_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    profile_id TEXT NOT NULL,
    dependencies JSONB NOT NULL,
    PRIMARY KEY (incident_id, environment, cluster_id, namespace, profile_id)
);
