-- Automatic discovery has no input template. Its generated template is a
-- separately immutable output, never a replacement of an existing binding.
ALTER TABLE product.extractions ADD COLUMN purpose text NOT NULL DEFAULT 'template'
    CHECK (purpose IN ('template','discovery'));
ALTER TABLE product.extractions ALTER COLUMN template_id DROP NOT NULL;
ALTER TABLE product.extractions ALTER COLUMN template_version_id DROP NOT NULL;
ALTER TABLE product.extractions ADD CONSTRAINT extraction_purpose_binding CHECK (
    (purpose='template' AND template_id IS NOT NULL AND template_version_id IS NOT NULL
        AND (payload->>'purpose' IS NULL OR payload->>'purpose'='template')
        AND payload->>'template_version' IS NOT NULL
        AND payload->'settings'->>'prompt_version' IS NOT NULL
        AND payload->'settings'->>'prompt_version' <> 'taffybop-discover/1')
    OR (purpose='discovery' AND template_id IS NULL AND template_version_id IS NULL
        AND payload->>'purpose' IS NOT DISTINCT FROM 'discovery' AND payload->>'template_version' IS NULL
        AND payload->'settings'->>'prompt_version' IS NOT DISTINCT FROM 'taffybop-discover/1'));

CREATE FUNCTION product.protect_extraction_purpose() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.purpose IS DISTINCT FROM OLD.purpose
        OR coalesce(NEW.payload->>'purpose','template') IS DISTINCT FROM coalesce(OLD.payload->>'purpose','template') THEN
        RAISE EXCEPTION 'extraction purpose is immutable' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER extraction_purpose_immutable BEFORE UPDATE ON product.extractions
    FOR EACH ROW EXECUTE FUNCTION product.protect_extraction_purpose();

CREATE TABLE product.discovery_outputs (
    extraction_id uuid PRIMARY KEY,
    owner_key text NOT NULL,
    document_id uuid NOT NULL,
    template_id uuid NOT NULL,
    template_version_id uuid NOT NULL,
    notes jsonb NOT NULL DEFAULT '[]'::jsonb,
    complete boolean NOT NULL,
    FOREIGN KEY(owner_key,document_id,extraction_id)
        REFERENCES product.extractions(owner_key,document_id,id),
    FOREIGN KEY(owner_key,template_id,template_version_id)
        REFERENCES product.template_versions(owner_key,template_id,id)
);
CREATE FUNCTION product.protect_discovery_output() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='UPDATE' AND product.may_scrub(OLD.document_id)
        AND (to_jsonb(NEW)-'notes') IS NOT DISTINCT FROM (to_jsonb(OLD)-'notes')
        AND NEW.notes='[]'::jsonb THEN RETURN NEW; END IF;
    RAISE EXCEPTION 'generated schema linkage is immutable' USING ERRCODE='23514';
END;
$$;
CREATE TRIGGER discovery_output_immutable BEFORE UPDATE OR DELETE ON product.discovery_outputs
    FOR EACH ROW EXECUTE FUNCTION product.protect_discovery_output();
CREATE FUNCTION product.validate_discovery_output() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS(SELECT 1 FROM product.extractions e WHERE e.id=NEW.extraction_id
        AND e.owner_key=NEW.owner_key AND e.document_id=NEW.document_id AND e.purpose='discovery'
        AND e.payload->>'status' IN ('succeeded','needs_review')) THEN
        RAISE EXCEPTION 'generated output requires a completed discovery' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE CONSTRAINT TRIGGER discovery_output_valid AFTER INSERT ON product.discovery_outputs
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION product.validate_discovery_output();

CREATE TABLE product.document_processes (
    id uuid PRIMARY KEY,
    owner_key text NOT NULL,
    document_id uuid NOT NULL,
    idempotency_key text NOT NULL CHECK(octet_length(idempotency_key) BETWEEN 1 AND 128 AND idempotency_key ~ '^[ -~]+$'),
    request jsonb NOT NULL,
    payload jsonb NOT NULL,
    UNIQUE(owner_key,id),
    UNIQUE(owner_key,idempotency_key),
    FOREIGN KEY(owner_key,document_id) REFERENCES product.documents(owner_key,id),
    CHECK(payload->>'id'=id::text),
    CHECK(payload->>'document_id'=document_id::text),
    CHECK(payload->>'status' IN ('queued','parsing','extracting','submission_unknown','succeeded','needs_review','failed'))
);
CREATE INDEX document_process_owned ON product.document_processes(owner_key,document_id,((payload->>'created_at')),id);
CREATE FUNCTION product.protect_document_process() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    binding text;
BEGIN
    IF TG_OP='UPDATE' AND product.may_scrub(OLD.document_id)
        AND (to_jsonb(NEW)-'payload') IS NOT DISTINCT FROM (to_jsonb(OLD)-'payload')
        AND NEW.payload=(OLD.payload || '{"notes":[],"raw_available":false}'::jsonb) THEN RETURN NEW; END IF;
    IF TG_OP='DELETE' OR ROW(NEW.id,NEW.owner_key,NEW.document_id,NEW.idempotency_key,NEW.request)
        IS DISTINCT FROM ROW(OLD.id,OLD.owner_key,OLD.document_id,OLD.idempotency_key,OLD.request)
        OR NEW.payload->'created_at' IS DISTINCT FROM OLD.payload->'created_at'
        OR OLD.payload->>'status' IN ('succeeded','needs_review','failed') THEN
        RAISE EXCEPTION 'process input and terminal output are immutable' USING ERRCODE='23514';
    END IF;
    FOREACH binding IN ARRAY ARRAY['parse_job_id','parse_result_id','extraction_id','template_id','template_version'] LOOP
        IF OLD.payload->>binding IS NOT NULL AND NEW.payload->>binding IS DISTINCT FROM OLD.payload->>binding THEN
            RAISE EXCEPTION 'process child binding is immutable' USING ERRCODE='23514';
        END IF;
    END LOOP;
    RETURN NEW;
END;
$$;
CREATE TRIGGER document_process_immutable BEFORE UPDATE OR DELETE ON product.document_processes
    FOR EACH ROW EXECUTE FUNCTION product.protect_document_process();

CREATE FUNCTION product.validate_process_children() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.payload->>'parse_job_id' IS NOT NULL AND NOT EXISTS(
        SELECT 1 FROM product.jobs j WHERE j.id=(NEW.payload->>'parse_job_id')::uuid
            AND j.owner_key=NEW.owner_key AND j.document_id=NEW.document_id) THEN
        RAISE EXCEPTION 'process parse job is not owned' USING ERRCODE='23514';
    END IF;
    IF NEW.payload->>'parse_result_id' IS NOT NULL AND NOT EXISTS(
        SELECT 1 FROM product.parse_results p WHERE p.id=(NEW.payload->>'parse_result_id')::uuid
            AND p.owner_key=NEW.owner_key AND p.document_id=NEW.document_id
            AND p.job_id=(NEW.payload->>'parse_job_id')::uuid) THEN
        RAISE EXCEPTION 'process parse result is not owned' USING ERRCODE='23514';
    END IF;
    IF NEW.payload->>'extraction_id' IS NOT NULL AND NOT EXISTS(
        SELECT 1 FROM product.extractions e WHERE e.id=(NEW.payload->>'extraction_id')::uuid
            AND e.owner_key=NEW.owner_key AND e.document_id=NEW.document_id
            AND e.parse_result_id=(NEW.payload->>'parse_result_id')::uuid AND e.purpose='discovery') THEN
        RAISE EXCEPTION 'process extraction is not owned' USING ERRCODE='23514';
    END IF;
    IF NEW.payload->>'template_id' IS NOT NULL AND NOT EXISTS(
        SELECT 1 FROM product.discovery_outputs o JOIN product.template_versions v ON v.id=o.template_version_id
            WHERE o.extraction_id=(NEW.payload->>'extraction_id')::uuid AND o.owner_key=NEW.owner_key
            AND o.document_id=NEW.document_id AND o.template_id=(NEW.payload->>'template_id')::uuid
            AND v.version=(NEW.payload->>'template_version')::integer) THEN
        RAISE EXCEPTION 'process generated schema is not owned' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE CONSTRAINT TRIGGER process_children_valid AFTER INSERT OR UPDATE ON product.document_processes
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION product.validate_process_children();
