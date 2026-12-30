-- Past Incidents that an operator reviewed. Rows are written only by the
-- operator tool; no worker or model output is stored here.
CREATE TABLE incident_memories (
    incident_id TEXT PRIMARY KEY,
    reference_document_id TEXT NOT NULL UNIQUE,
    revision INTEGER NOT NULL CHECK (revision >= 1),
    review_status TEXT NOT NULL CHECK (
        review_status IN ('draft', 'approved', 'retired')
    ),
    cluster_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    service TEXT NOT NULL,
    occurred_at TIMESTAMPTZ NOT NULL,
    reviewed_at TIMESTAMPTZ NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL CHECK (length(btrim(content)) > 0),
    content_hash TEXT NOT NULL CHECK (content_hash ~ '^sha256:[a-f0-9]{64}$'),
    document JSONB NOT NULL,
    CHECK (occurred_at <= reviewed_at)
);

CREATE INDEX incident_memories_scope_idx
    ON incident_memories (cluster_id, namespace, service, occurred_at DESC)
    WHERE review_status = 'approved';

-- Every version stays readable, so a correction never hides what was approved.
CREATE TABLE incident_memory_revisions (
    incident_id TEXT NOT NULL
        REFERENCES incident_memories (incident_id) ON DELETE RESTRICT,
    revision INTEGER NOT NULL CHECK (revision >= 1),
    action TEXT NOT NULL CHECK (action IN ('RECORDED', 'REVISED', 'RETRACTED')),
    actor TEXT NOT NULL CHECK (length(btrim(actor)) > 0),
    reason TEXT,
    changed_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    document JSONB NOT NULL,
    PRIMARY KEY (incident_id, revision)
);
