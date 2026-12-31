CREATE TABLE deployment_changes (
    cluster_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    service TEXT NOT NULL,
    change_id TEXT NOT NULL,
    deployed_at TIMESTAMPTZ NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    version TEXT NOT NULL,
    git_commit TEXT NOT NULL CHECK (git_commit ~ '^([0-9a-f]{40}|[0-9a-f]{64})$'),
    changed_config_keys TEXT[] NOT NULL,
    rollback_of TEXT,
    PRIMARY KEY (cluster_id, namespace, service, change_id),
    FOREIGN KEY (cluster_id, namespace, service, rollback_of)
        REFERENCES deployment_changes (cluster_id, namespace, service, change_id),
    CHECK (rollback_of IS DISTINCT FROM change_id)
);

CREATE INDEX deployment_changes_scope_time_idx
    ON deployment_changes (cluster_id, namespace, service, deployed_at, change_id);
