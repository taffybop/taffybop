-- PX4: immutable saved-parse extraction intent, fenced attempts, and reviews.
ALTER TABLE product.parse_results ADD CONSTRAINT parse_result_owner_document_id
    UNIQUE (owner_key, document_id, id);

CREATE TABLE product.extractions (
    id uuid PRIMARY KEY,
    owner_key text NOT NULL,
    document_id uuid NOT NULL,
    parse_result_id uuid NOT NULL,
    template_id uuid NOT NULL,
    template_version_id uuid NOT NULL,
    idempotency_key text NOT NULL CHECK (octet_length(idempotency_key) BETWEEN 1 AND 128
        AND idempotency_key ~ '^[ -~]+$'),
    payload jsonb NOT NULL,
    raw_artifact_id uuid,
    claim_token uuid,
    lease_until timestamptz,
    UNIQUE (owner_key, id),
    UNIQUE (owner_key, idempotency_key),
    FOREIGN KEY (owner_key, document_id, parse_result_id)
        REFERENCES product.parse_results(owner_key, document_id, id),
    FOREIGN KEY (owner_key, template_id, template_version_id)
        REFERENCES product.template_versions(owner_key, template_id, id),
    FOREIGN KEY (owner_key, document_id, raw_artifact_id)
        REFERENCES product.artifacts(owner_key, document_id, id) DEFERRABLE INITIALLY DEFERRED,
    CHECK ((payload->>'id') IS NOT DISTINCT FROM id::text),
    CHECK ((payload->>'document_id') IS NOT DISTINCT FROM document_id::text),
    CHECK ((payload->>'parse_result_id') IS NOT DISTINCT FROM parse_result_id::text),
    CHECK ((payload->>'template_id') IS NOT DISTINCT FROM template_id::text),
    CHECK ((payload->>'template_version_id') IS NOT DISTINCT FROM template_version_id::text),
    CHECK ((payload->'raw_artifact'->>'id') IS NOT DISTINCT FROM raw_artifact_id::text),
    CHECK (payload->>'status' IN ('queued','extracting','submission_unknown','succeeded','needs_review','failed')),
    CHECK ((claim_token IS NULL) = (lease_until IS NULL))
);
CREATE INDEX extraction_owned_history ON product.extractions(owner_key, document_id, ((payload->>'created_at')), id);
CREATE INDEX extraction_pending ON product.extractions((payload->>'status'), ((payload->>'created_at')), id);

CREATE TABLE product.extraction_reviews (
    id uuid PRIMARY KEY,
    owner_key text NOT NULL,
    extraction_id uuid NOT NULL,
    revision integer NOT NULL CHECK (revision > 0),
    payload jsonb NOT NULL,
    UNIQUE (owner_key, extraction_id, revision),
    FOREIGN KEY (owner_key, extraction_id) REFERENCES product.extractions(owner_key, id),
    CHECK ((payload->>'id') IS NOT DISTINCT FROM id::text),
    CHECK ((payload->>'extraction_id') IS NOT DISTINCT FROM extraction_id::text),
    CHECK ((payload->>'revision')::integer = revision)
);

CREATE FUNCTION product.protect_extraction() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' OR TG_TABLE_NAME = 'extraction_reviews' THEN
        RAISE EXCEPTION 'extraction history is immutable' USING ERRCODE = '23514';
    END IF;
    IF ROW(NEW.id,NEW.owner_key,NEW.document_id,NEW.parse_result_id,NEW.template_id,NEW.template_version_id,NEW.idempotency_key)
       IS DISTINCT FROM
       ROW(OLD.id,OLD.owner_key,OLD.document_id,OLD.parse_result_id,OLD.template_id,OLD.template_version_id,OLD.idempotency_key)
       OR ROW(NEW.payload->'settings',NEW.payload->'created_at',NEW.payload->'parse_sha256',NEW.payload->'template_version',NEW.payload->'evidence_kind')
       IS DISTINCT FROM
       ROW(OLD.payload->'settings',OLD.payload->'created_at',OLD.payload->'parse_sha256',OLD.payload->'template_version',OLD.payload->'evidence_kind')
       OR OLD.payload->>'status' IN ('succeeded','needs_review','failed') THEN
        RAISE EXCEPTION 'extraction intent and terminal output are immutable' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER extraction_immutable BEFORE UPDATE OR DELETE ON product.extractions
    FOR EACH ROW EXECUTE FUNCTION product.protect_extraction();
CREATE TRIGGER extraction_reviews_immutable BEFORE UPDATE OR DELETE ON product.extraction_reviews
    FOR EACH ROW EXECUTE FUNCTION product.protect_extraction();
