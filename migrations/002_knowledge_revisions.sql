CREATE TABLE IF NOT EXISTS knowledge_documents (
    document_id UUID PRIMARY KEY,
    scope TEXT NOT NULL,
    title VARCHAR(255) NOT NULL,
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    current_revision_id UUID
);

CREATE TABLE IF NOT EXISTS knowledge_revisions (
    revision_id UUID PRIMARY KEY,
    document_id UUID NOT NULL REFERENCES knowledge_documents(document_id),
    scope TEXT NOT NULL,
    title VARCHAR(255) NOT NULL,
    content TEXT NOT NULL,
    originating_question TEXT NOT NULL DEFAULT '',
    content_sha256 CHAR(64) NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('draft', 'approved', 'indexing_failed', 'published')),
    proposed_by TEXT NOT NULL,
    proposed_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    index_error TEXT,
    file_path TEXT
);

CREATE TABLE IF NOT EXISTS knowledge_revision_approvals (
    revision_id UUID PRIMARY KEY REFERENCES knowledge_revisions(revision_id),
    document_id UUID NOT NULL REFERENCES knowledge_documents(document_id),
    scope TEXT NOT NULL,
    content_sha256 CHAR(64) NOT NULL,
    approved_by TEXT NOT NULL,
    approved_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    approval_statement TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS knowledge_revision_publications (
    revision_id UUID PRIMARY KEY REFERENCES knowledge_revisions(revision_id),
    document_id UUID NOT NULL REFERENCES knowledge_documents(document_id),
    scope TEXT NOT NULL,
    published_by TEXT NOT NULL,
    published_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    chunk_count INTEGER NOT NULL,
    file_path TEXT NOT NULL
);

ALTER TABLE knowledge_revisions ADD COLUMN IF NOT EXISTS originating_question TEXT NOT NULL DEFAULT '';
ALTER TABLE knowledge_revisions ADD COLUMN IF NOT EXISTS file_path TEXT;
ALTER TABLE knowledge_revision_publications ADD COLUMN IF NOT EXISTS file_path TEXT;

ALTER TABLE document_chunks ADD COLUMN IF NOT EXISTS scope TEXT NOT NULL DEFAULT 'global';
ALTER TABLE document_chunks ADD COLUMN IF NOT EXISTS document_id UUID;
ALTER TABLE document_chunks ADD COLUMN IF NOT EXISTS approved_revision_id UUID;
ALTER TABLE document_chunks ADD COLUMN IF NOT EXISTS approved_by TEXT;
ALTER TABLE document_chunks ADD COLUMN IF NOT EXISTS approved_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_document_chunks_scope ON document_chunks(scope);
CREATE INDEX IF NOT EXISTS idx_document_chunks_approved_revision ON document_chunks(approved_revision_id);
