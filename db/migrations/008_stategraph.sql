-- The temporal StateGraph. Columns beside `document` exist only to select rows;
-- the document is the validated graph record. Intervals have their own key, in the
-- order they were recorded: a state that leaves and returns within one observation
-- time has two intervals with the same record ID.
CREATE TABLE stategraph_entities (
    entity_id TEXT PRIMARY KEY,
    domain TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    identity_type TEXT NOT NULL,
    name TEXT NOT NULL,
    cluster_id TEXT,
    namespace TEXT,
    api_version TEXT,
    last_seen_at TIMESTAMPTZ NOT NULL,
    document JSONB NOT NULL
);

CREATE INDEX stategraph_entities_lookup_idx
    ON stategraph_entities (cluster_id, namespace, name);

CREATE TABLE stategraph_snapshots (
    interval_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    entity_id TEXT NOT NULL REFERENCES stategraph_entities (entity_id),
    valid_from TIMESTAMPTZ NOT NULL,
    valid_to TIMESTAMPTZ,
    document JSONB NOT NULL
);

CREATE INDEX stategraph_snapshots_entity_idx
    ON stategraph_snapshots (entity_id, interval_id);
CREATE INDEX stategraph_snapshots_closed_idx ON stategraph_snapshots (valid_to);

CREATE TABLE stategraph_relations (
    interval_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    relation_key TEXT NOT NULL,
    relation_type TEXT NOT NULL,
    reference_key TEXT NOT NULL,
    source_entity_id TEXT NOT NULL REFERENCES stategraph_entities (entity_id),
    destination_entity_id TEXT NOT NULL REFERENCES stategraph_entities (entity_id),
    valid_from TIMESTAMPTZ NOT NULL,
    valid_to TIMESTAMPTZ,
    document JSONB NOT NULL
);

CREATE INDEX stategraph_relations_key_idx
    ON stategraph_relations (relation_key, interval_id);
CREATE INDEX stategraph_relations_closed_idx ON stategraph_relations (valid_to);
CREATE INDEX stategraph_relations_source_idx
    ON stategraph_relations (source_entity_id, valid_from);
CREATE INDEX stategraph_relations_destination_idx
    ON stategraph_relations (destination_entity_id, valid_from);

CREATE TABLE stategraph_events (
    event_id TEXT PRIMARY KEY,
    entity_id TEXT NOT NULL REFERENCES stategraph_entities (entity_id),
    first_seen_at TIMESTAMPTZ NOT NULL,
    last_seen_at TIMESTAMPTZ NOT NULL,
    document JSONB NOT NULL
);

CREATE INDEX stategraph_events_entity_time_idx
    ON stategraph_events (entity_id, last_seen_at);

-- Keeps the history behind one frozen Context longer than ordinary history.
CREATE TABLE stategraph_history_pins (
    incident_id TEXT PRIMARY KEY,
    window_start TIMESTAMPTZ NOT NULL,
    window_end TIMESTAMPTZ NOT NULL,
    pinned_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE stategraph_history_pin_entities (
    incident_id TEXT NOT NULL REFERENCES stategraph_history_pins (incident_id)
        ON DELETE CASCADE,
    entity_id TEXT NOT NULL REFERENCES stategraph_entities (entity_id),
    PRIMARY KEY (incident_id, entity_id)
);

CREATE INDEX stategraph_history_pin_entities_entity_idx
    ON stategraph_history_pin_entities (entity_id);

-- The journal records which cycles were applied to a graph. This graph is empty, so
-- a cycle applied to an earlier store must not count: its retry would be skipped.
DELETE FROM stategraph_observation_cycles;
