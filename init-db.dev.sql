-- Runs once on first database initialization (empty data volume).
-- The test/dev schema requires the pgvector extension for embeddings.
CREATE EXTENSION IF NOT EXISTS vector;
