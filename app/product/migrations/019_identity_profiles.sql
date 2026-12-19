-- Verified display claims are separate from issuer/subject identity and grants.
-- Existing identities and owner keys remain unchanged; email is not unique.
CREATE TABLE product.identity_profiles (
    owner_key text PRIMARY KEY REFERENCES product.identities(owner_key),
    email text NOT NULL CHECK (length(email) BETWEEN 3 AND 254),
    email_verified boolean NOT NULL CHECK (email_verified),
    display_name text CHECK (display_name IS NULL OR length(display_name) BETWEEN 1 AND 200),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
