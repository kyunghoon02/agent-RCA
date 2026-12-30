-- The embedded text also holds the title, which chunk_text and content_hash do
-- not cover. Rows without a value are embedded again once by the next sync.
ALTER TABLE operational_knowledge_chunks
    ADD COLUMN embedded_text_hash TEXT CHECK (
        embedded_text_hash ~ '^sha256:[a-f0-9]{64}$'
    );
