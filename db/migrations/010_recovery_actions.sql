-- What an operator did about an Incident, and what the SLIs showed afterwards.
-- Rows of recovery_actions come only from the operator tool. Nothing here starts,
-- stops or changes a service, and no verdict states that an action was the cause.
CREATE TABLE recovery_actions (
    action_id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL REFERENCES incidents (incident_id) ON DELETE CASCADE,
    performed_at TIMESTAMPTZ NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL,
    document JSONB NOT NULL,
    retracted_at TIMESTAMPTZ,
    retracted_by TEXT,
    retraction_reason TEXT,
    CHECK (performed_at <= recorded_at),
    CHECK (
        (retracted_at IS NULL) = (retracted_by IS NULL)
        AND (retracted_at IS NULL) = (retraction_reason IS NULL)
    )
);

CREATE INDEX recovery_actions_incident_time_idx
    ON recovery_actions (incident_id, performed_at, action_id);

-- One verification per action. window_end is the next period to read; a worker
-- sets it once it knows the adapter's policy, so it is empty at first.
CREATE TABLE recovery_verifications (
    action_id TEXT PRIMARY KEY
        REFERENCES recovery_actions (action_id) ON DELETE CASCADE,
    state TEXT NOT NULL DEFAULT 'READY'
        CHECK (state IN ('READY', 'RUNNING', 'COMPLETED', 'CANCELLED')),
    available_at TIMESTAMPTZ NOT NULL,
    window_end TIMESTAMPTZ,
    claim_token TEXT,
    worker_id TEXT,
    lease_expires_at TIMESTAMPTZ,
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    completed_at TIMESTAMPTZ,
    CHECK (
        (state = 'RUNNING') = (claim_token IS NOT NULL)
        AND (state = 'RUNNING') = (worker_id IS NOT NULL)
        AND (state = 'RUNNING') = (lease_expires_at IS NOT NULL)
    ),
    CHECK ((state IN ('COMPLETED', 'CANCELLED')) = (completed_at IS NOT NULL))
);

CREATE INDEX recovery_verifications_claim_idx
    ON recovery_verifications (available_at, action_id)
    WHERE state IN ('READY', 'RUNNING');

-- Every period that was judged. A later check never overwrites an earlier one.
CREATE TABLE recovery_checks (
    check_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    action_id TEXT NOT NULL REFERENCES recovery_actions (action_id) ON DELETE CASCADE,
    verdict TEXT NOT NULL
        CHECK (verdict IN ('RECOVERED', 'NOT_RECOVERED', 'INSUFFICIENT_DATA')),
    checked_at TIMESTAMPTZ NOT NULL,
    document JSONB NOT NULL
);

CREATE INDEX recovery_checks_action_idx ON recovery_checks (action_id, check_id);
