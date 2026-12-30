-- Models with different dimensions share the table. Existing rows are kept; the
-- column type held all of them at 1536 until now.
DROP INDEX operational_knowledge_chunks_embedding_hnsw_idx;

ALTER TABLE operational_knowledge_chunks
    ADD COLUMN embedding_dimensions INTEGER NOT NULL DEFAULT 1536;

ALTER TABLE operational_knowledge_chunks
    ALTER COLUMN embedding_dimensions DROP DEFAULT,
    ALTER COLUMN embedding TYPE VECTOR;

ALTER TABLE operational_knowledge_chunks
    ADD CONSTRAINT operational_knowledge_chunks_dimensions_check
        CHECK (vector_dims(embedding) = embedding_dimensions);

-- An HNSW index needs fixed dimensions, at most 2000 for this type. Models above
-- that, such as the 2560 of qwen3-embedding:4b, are compared exactly. So is every
-- bounded search today, because it filters by document before it ranks.
CREATE INDEX operational_knowledge_chunks_embedding_1024_hnsw_idx
    ON operational_knowledge_chunks
    USING hnsw ((embedding::VECTOR(1024)) vector_cosine_ops)
    WHERE embedding_dimensions = 1024;

CREATE INDEX operational_knowledge_chunks_embedding_1536_hnsw_idx
    ON operational_knowledge_chunks
    USING hnsw ((embedding::VECTOR(1536)) vector_cosine_ops)
    WHERE embedding_dimensions = 1536;
