-- Private transport authority binds existing finite resource envelopes.
-- Neither resource reservations nor evidence hashes guarantee a monetary cap.
CREATE TABLE product.extraction_transport_authorizations (
    id uuid PRIMARY KEY,
    allowance_id uuid NOT NULL UNIQUE REFERENCES product.extraction_allowances(id),
    owner_key text NOT NULL REFERENCES product.owners(owner_key),
    authorization_reference text NOT NULL UNIQUE,
    authorization_evidence_sha256 text NOT NULL UNIQUE CHECK(authorization_evidence_sha256 ~ '^[0-9a-f]{64}$'),
    manifest_sha256 text NOT NULL CHECK(manifest_sha256 ~ '^[0-9a-f]{64}$'),
    payload jsonb NOT NULL,
    CHECK(payload->>'id' IS NOT DISTINCT FROM id::text),
    CHECK(payload->>'allowance_id' IS NOT DISTINCT FROM allowance_id::text),
    CHECK(payload->>'owner_key' IS NOT DISTINCT FROM owner_key),
    CHECK(payload->>'authorization_reference' IS NOT DISTINCT FROM authorization_reference),
    CHECK(payload->>'authorization_evidence_sha256' IS NOT DISTINCT FROM authorization_evidence_sha256),
    CHECK(payload->>'endpoint_kind' IN ('local_loopback','remote_https')),
    CHECK(payload->>'limits_kind' IS NOT DISTINCT FROM 'finite-resource-envelope-not-a-monetary-bound')
);
CREATE TABLE product.extraction_transport_dispatches (
    run_id uuid PRIMARY KEY REFERENCES product.extraction_allowance_reservations(run_id),
    authorization_id uuid NOT NULL REFERENCES product.extraction_transport_authorizations(id),
    claim_token uuid NOT NULL,
    request_sha256 text NOT NULL CHECK(request_sha256 ~ '^[0-9a-f]{64}$'),
    issued_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TRIGGER extraction_transport_authority_immutable BEFORE UPDATE OR DELETE ON product.extraction_transport_authorizations
    FOR EACH ROW EXECUTE FUNCTION product.protect_extraction_allowance();
CREATE TRIGGER extraction_transport_dispatch_immutable BEFORE UPDATE OR DELETE ON product.extraction_transport_dispatches
    FOR EACH ROW EXECUTE FUNCTION product.protect_extraction_allowance();

CREATE FUNCTION product.check_extraction_dispatch() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE a product.extraction_transport_authorizations%ROWTYPE; e product.extractions%ROWTYPE; envelope jsonb;
BEGIN
    PERFORM pg_advisory_xact_lock(729041,103);
    PERFORM pg_advisory_xact_lock(729041,107);
    SELECT * INTO a FROM product.extraction_transport_authorizations WHERE id=NEW.authorization_id;
    SELECT * INTO e FROM product.extractions WHERE id=NEW.run_id;
    SELECT payload INTO envelope FROM product.extraction_allowances WHERE id=a.allowance_id;
    IF a.id IS NULL OR e.id IS NULL OR envelope IS NULL
        OR e.owner_key IS DISTINCT FROM a.owner_key
        OR e.claim_token IS DISTINCT FROM NEW.claim_token OR e.lease_until<=clock_timestamp()
        OR e.payload->>'status' IS DISTINCT FROM 'extracting'
        OR e.payload->'settings' IS DISTINCT FROM a.payload->'settings'
        OR e.payload->'settings' IS DISTINCT FROM envelope->'settings'
        OR NOT(envelope->'run_ids' @> jsonb_build_array(e.id::text))
        OR (a.payload->>'expires_at')::timestamptz<=clock_timestamp()
        OR (envelope->>'expires_at')::timestamptz<=clock_timestamp()
        OR NOT EXISTS(SELECT 1 FROM product.extraction_allowance_reservations r WHERE r.run_id=e.id AND r.allowance_id=a.allowance_id)
        OR NOT EXISTS(SELECT 1 FROM product.extraction_credit_reservations r WHERE r.run_id=e.id) THEN
        RAISE EXCEPTION 'extraction dispatch is outside registered authority' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER extraction_dispatch_valid BEFORE INSERT ON product.extraction_transport_dispatches
    FOR EACH ROW EXECUTE FUNCTION product.check_extraction_dispatch();
