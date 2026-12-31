CREATE TABLE investigation_outbox (
    report_id TEXT PRIMARY KEY REFERENCES rca_reports(report_id) ON DELETE CASCADE,
    incident JSONB NOT NULL,
    available_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX investigation_outbox_available_idx
    ON investigation_outbox (available_at, report_id);
