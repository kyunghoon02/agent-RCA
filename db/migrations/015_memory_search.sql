-- Built-in array GIN supports literal substrings in any language without extensions.
-- One- and two-character entries preserve short operator queries.
CREATE FUNCTION incident_memory_search_grams(memory_title text, memory_content text)
RETURNS text[]
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
SET search_path = pg_catalog
AS $$
    SELECT ARRAY(
        SELECT DISTINCT substr(source.body, character_index.idx, width.size)
        FROM (VALUES (lower(memory_title)), (lower(memory_content))) AS source(body)
        CROSS JOIN generate_series(1, char_length(source.body)) AS character_index(idx)
        CROSS JOIN generate_series(1, 3) AS width(size)
        WHERE character_index.idx + width.size - 1 <= char_length(source.body)
    )
$$;

ALTER TABLE incident_memories ADD COLUMN search_grams text[]
    GENERATED ALWAYS AS (incident_memory_search_grams(title, content)) STORED;

CREATE INDEX incident_memories_search_grams_idx
    ON incident_memories USING gin (search_grams)
    WHERE review_status = 'approved';
