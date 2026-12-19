-- OIDC principals are bound to issuer + subject, never a mutable email address.
CREATE TABLE product.identities (
    owner_key text PRIMARY KEY REFERENCES product.owners(owner_key),
    issuer text NOT NULL,
    subject text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (issuer, subject)
);
CREATE TABLE product.sessions (
    token_hash text PRIMARY KEY CHECK (length(token_hash) = 64),
    owner_key text NOT NULL REFERENCES product.owners(owner_key),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    CHECK (expires_at > created_at)
);
CREATE INDEX sessions_owner_idx ON product.sessions(owner_key);
CREATE TABLE product.api_keys (
    id uuid PRIMARY KEY,
    owner_key text NOT NULL REFERENCES product.owners(owner_key),
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 80),
    token_hash text NOT NULL UNIQUE CHECK (length(token_hash) = 64),
    prefix text NOT NULL,
    scopes text[] NOT NULL CHECK (cardinality(scopes) BETWEEN 1 AND 2
        AND scopes <@ ARRAY['read', 'write']::text[]),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    CHECK (expires_at > created_at)
);
CREATE INDEX api_keys_owner_idx ON product.api_keys(owner_key, created_at DESC);
CREATE TABLE product.oauth_states (
    key_hash text PRIMARY KEY,
    value text NOT NULL,
    expires_at timestamptz NOT NULL
);
