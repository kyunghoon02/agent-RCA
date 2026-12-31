CREATE TABLE investigation_queue (
    incident_id TEXT PRIMARY KEY REFERENCES incidents (incident_id) ON DELETE CASCADE,
    report_id TEXT NOT NULL REFERENCES rca_reports (report_id) ON DELETE CASCADE,
    incident_snapshot JSONB,
    service_scope TEXT[] NOT NULL,
    priority SMALLINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'completed', 'failed')),
    enqueued_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    available_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    attempt INTEGER NOT NULL DEFAULT 0 CHECK (attempt BETWEEN 0 AND 3),
    worker_id TEXT,
    token UUID,
    lease_until TIMESTAMPTZ,
    CHECK (
        (status = 'running' AND worker_id IS NOT NULL AND token IS NOT NULL
            AND lease_until IS NOT NULL)
        OR
        (status <> 'running' AND worker_id IS NULL AND token IS NULL
            AND lease_until IS NULL)
    )
);

CREATE INDEX investigation_queue_ready_idx ON investigation_queue (available_at)
    WHERE status = 'queued';

CREATE INDEX investigation_queue_running_idx ON investigation_queue (lease_until)
    WHERE status = 'running';
