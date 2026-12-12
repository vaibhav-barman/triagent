-- Triagent relational schema for incident tickets and remediation PR drafts.
-- LangGraph AsyncPostgresSaver manages its own checkpoint tables via setup().

CREATE TABLE IF NOT EXISTS tickets (
    ticket_id TEXT PRIMARY KEY,
    service TEXT NOT NULL,
    severity TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('open', 'investigating', 'mitigated', 'resolved', 'closed')),
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    error_signature TEXT,
    stacktrace TEXT,
    root_cause_summary TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_tickets_service ON tickets (service);
CREATE INDEX IF NOT EXISTS idx_tickets_status ON tickets (status);

CREATE TABLE IF NOT EXISTS remediation_prs (
    pr_id TEXT PRIMARY KEY,
    service TEXT NOT NULL,
    branch_name TEXT NOT NULL,
    patch_description TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'open', 'merged', 'closed')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_remediation_prs_service ON remediation_prs (service);
