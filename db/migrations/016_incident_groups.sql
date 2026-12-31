CREATE TABLE incident_groups (
    group_id TEXT PRIMARY KEY,
    signature TEXT NOT NULL,
    anchor_onset TIMESTAMPTZ NOT NULL,
    anchor_agent_run_id TEXT NOT NULL REFERENCES agent_runs(agent_run_id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    blocked_at TIMESTAMPTZ,
    reserved_for TEXT UNIQUE REFERENCES incidents(incident_id)
);

CREATE INDEX incident_groups_lookup_idx
    ON incident_groups (hashtextextended(signature, 0), anchor_onset)
    WHERE blocked_at IS NULL AND reserved_for IS NULL;

CREATE TABLE incident_group_members (
    incident_id TEXT PRIMARY KEY REFERENCES incidents(incident_id),
    group_id TEXT NOT NULL REFERENCES incident_groups(group_id),
    context_id TEXT NOT NULL REFERENCES context_packages(context_id),
    report_id TEXT NOT NULL REFERENCES rca_reports(report_id),
    role TEXT NOT NULL CHECK (role IN ('anchor', 'complement')),
    candidate JSONB NOT NULL,
    joined_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (group_id, role)
);
