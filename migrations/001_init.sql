CREATE TABLE jobs (
    id              uuid PRIMARY KEY,
    state           text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'running', 'done', 'failed')),
    attempts        int NOT NULL DEFAULT 0,
    -- A queued job can start at this time. For a running job, this is the end of the lease.
    available_at    timestamptz NOT NULL DEFAULT now(),
    lease_token     uuid,
    client_hash     bytea NOT NULL,
    idempotency_key text,
    request_hash    bytea NOT NULL,
    document        bytea,
    -- "json" and not "jsonb": OCR text can contain \u0000, and jsonb refuses it.
    fields          json NOT NULL,
    result          json,
    error_code      text,
    error_message   text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    expires_at      timestamptz,
    UNIQUE (client_hash, idempotency_key),
    -- The database refuses a finished job that keeps its document.
    CHECK ((state IN ('queued', 'running')) = (document IS NOT NULL)),
    CHECK ((state IN ('done', 'failed')) = (expires_at IS NOT NULL))
);

CREATE INDEX jobs_active ON jobs (available_at) WHERE state IN ('queued', 'running');
CREATE INDEX jobs_expired ON jobs (expires_at) WHERE expires_at IS NOT NULL;

-- One row for each accepted run. The limits count these rows, so they outlive the jobs.
CREATE TABLE runs (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    client_hash bytea NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX runs_client ON runs (client_hash, created_at);
CREATE INDEX runs_created ON runs (created_at);

-- The key for the hash of a client address. One row only.
CREATE TABLE client_key (
    only_row boolean PRIMARY KEY DEFAULT true CHECK (only_row),
    key      text NOT NULL
);

INSERT INTO client_key (key) VALUES (gen_random_uuid()::text || gen_random_uuid()::text);
