CREATE TABLE discovery_checkpoints (
    environment TEXT NOT NULL,
    cluster_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    observed_at TIMESTAMPTZ NOT NULL,
    kind TEXT NOT NULL,
    batch_id UUID NOT NULL,
    state JSONB NOT NULL,
    PRIMARY KEY (environment, cluster_id, namespace, observed_at, kind, batch_id)
);

CREATE INDEX discovery_batches_replay
    ON discovery_batches (environment, cluster_id, namespace, observed_at, kind, batch_id);
