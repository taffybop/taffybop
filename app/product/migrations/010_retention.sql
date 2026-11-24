-- Explicit owner resource policies and replayable content revocation.
CREATE TABLE product.resource_policies (
    policy_id text NOT NULL,
    version integer NOT NULL CHECK(version>0),
    payload jsonb NOT NULL,
    PRIMARY KEY(policy_id,version)
);
CREATE TABLE product.owner_resource_policies (
    owner_key text PRIMARY KEY REFERENCES product.owners(owner_key),
    policy_id text NOT NULL,
    policy_version integer NOT NULL,
    FOREIGN KEY(policy_id,policy_version) REFERENCES product.resource_policies(policy_id,version)
);
CREATE TABLE product.document_revocations (
    document_id uuid PRIMARY KEY,
    owner_key text NOT NULL,
    reason text NOT NULL CHECK(reason IN ('deleted','expired')),
    revoked_at timestamptz NOT NULL CHECK(isfinite(revoked_at)),
    FOREIGN KEY(owner_key,document_id) REFERENCES product.documents(owner_key,id)
);
CREATE TABLE product.artifact_purges (
    artifact_id uuid PRIMARY KEY REFERENCES product.artifacts(id),
    purged_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE product.document_content_purges (
    document_id uuid PRIMARY KEY REFERENCES product.documents(id),
    purged_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE product.deletion_ledger_binding (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    ledger_id uuid NOT NULL
);
CREATE TRIGGER deletion_ledger_binding_immutable BEFORE UPDATE OR DELETE ON product.deletion_ledger_binding
    FOR EACH ROW EXECUTE FUNCTION product.protect_customer_quota_record();
CREATE TRIGGER resource_policy_immutable BEFORE UPDATE OR DELETE ON product.resource_policies
    FOR EACH ROW EXECUTE FUNCTION product.protect_customer_quota_record();
CREATE TRIGGER revocation_immutable BEFORE UPDATE OR DELETE ON product.document_revocations
    FOR EACH ROW EXECUTE FUNCTION product.protect_customer_quota_record();
CREATE TRIGGER artifact_purge_immutable BEFORE UPDATE OR DELETE ON product.artifact_purges
    FOR EACH ROW EXECUTE FUNCTION product.protect_customer_quota_record();
CREATE TRIGGER content_purge_immutable BEFORE UPDATE OR DELETE ON product.document_content_purges
    FOR EACH ROW EXECUTE FUNCTION product.protect_customer_quota_record();

CREATE FUNCTION product.retention_terminal(document uuid) RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT EXISTS(SELECT 1 FROM product.documents d JOIN product.document_revocations r ON r.document_id=d.id
        WHERE d.id=document AND d.state IN ('deleted','expired'))
    AND NOT EXISTS(SELECT 1 FROM product.jobs WHERE document_id=document
        AND payload->>'status' NOT IN ('succeeded','failed','cancelled'))
    AND NOT EXISTS(SELECT 1 FROM product.extractions WHERE document_id=document
        AND payload->>'status' NOT IN ('succeeded','needs_review','failed'));
$$;
CREATE FUNCTION product.check_content_purge() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT product.retention_terminal(NEW.document_id) THEN
        RAISE EXCEPTION 'content purge requires revoked source and terminal work' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER content_purge_valid BEFORE INSERT ON product.document_content_purges
    FOR EACH ROW EXECUTE FUNCTION product.check_content_purge();

CREATE FUNCTION product.scrub_parse(value jsonb) RETURNS jsonb LANGUAGE sql IMMUTABLE AS $$
    SELECT value || '{"markdown":{"state":"not_returned","pages":[]},"text":{"state":"not_returned","pages":[]},"warnings":[]}'::jsonb;
$$;
CREATE FUNCTION product.scrub_extraction(value jsonb) RETURNS jsonb LANGUAGE sql IMMUTABLE AS $$
    SELECT value || '{"values":null,"fields":[],"issues":["source_deleted"]}'::jsonb;
$$;
CREATE FUNCTION product.may_scrub(document uuid) RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT EXISTS(SELECT 1 FROM product.document_content_purges WHERE document_id=document)
        AND product.retention_terminal(document);
$$;

-- Normal immutable captures remain protected; only exact terminal scrub shapes are allowed.
CREATE OR REPLACE FUNCTION product.protect_capture() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF TG_TABLE_NAME = 'parse_results' THEN
            IF product.may_scrub(OLD.document_id)
                AND (to_jsonb(NEW)-'payload') IS NOT DISTINCT FROM (to_jsonb(OLD)-'payload')
                AND NEW.payload = product.scrub_parse(OLD.payload) THEN RETURN NEW; END IF;
        ELSIF TG_TABLE_NAME = 'documents' THEN
            IF product.may_scrub(OLD.id)
                AND (to_jsonb(NEW)-'display_name') IS NOT DISTINCT FROM (to_jsonb(OLD)-'display_name')
                AND NEW.display_name='deleted-document' THEN RETURN NEW; END IF;
        END IF;
    END IF;
    IF TG_TABLE_NAME IN ('artifacts', 'parse_results') THEN
        RAISE EXCEPTION '% captures are immutable', TG_TABLE_NAME USING ERRCODE = '23514';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'records must be revoked, not deleted' USING ERRCODE = '23514';
    END IF;
    IF TG_TABLE_NAME = 'documents' THEN
        IF ROW(NEW.id, NEW.owner_key, NEW.display_name, NEW.page_count,
               NEW.created_at, NEW.source_artifact_id)
           IS DISTINCT FROM
           ROW(OLD.id, OLD.owner_key, OLD.display_name, OLD.page_count,
               OLD.created_at, OLD.source_artifact_id) THEN
            RAISE EXCEPTION 'document identity and source are immutable' USING ERRCODE = '23514';
        END IF;
    ELSE
        IF ROW(NEW.id, NEW.owner_key, NEW.document_id, NEW.idempotency_key,
               NEW.payload->'settings', NEW.payload->'created_at', NEW.payload->'attempt',
               NEW.payload->'schema_version', NEW.payload->'stage')
           IS DISTINCT FROM
           ROW(OLD.id, OLD.owner_key, OLD.document_id, OLD.idempotency_key,
               OLD.payload->'settings', OLD.payload->'created_at', OLD.payload->'attempt',
               OLD.payload->'schema_version', OLD.payload->'stage') THEN
            RAISE EXCEPTION 'job identity and settings are immutable' USING ERRCODE = '23514';
        END IF;
        IF OLD.payload->>'status' IN ('succeeded', 'failed', 'cancelled')
           AND (NEW.payload - 'usage' - 'updated_at') IS DISTINCT FROM (OLD.payload - 'usage' - 'updated_at') THEN
            RAISE EXCEPTION 'terminal job capture is immutable except usage reconciliation'
                USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION product.protect_extraction() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    source_document uuid;
BEGIN
    IF TG_OP='UPDATE' THEN
        IF TG_TABLE_NAME='extractions' THEN
            source_document := OLD.document_id;
            IF product.may_scrub(source_document)
                AND (to_jsonb(NEW)-'payload') IS NOT DISTINCT FROM (to_jsonb(OLD)-'payload')
                AND NEW.payload=product.scrub_extraction(OLD.payload) THEN RETURN NEW; END IF;
        ELSE
            SELECT document_id INTO source_document FROM product.extractions WHERE id=OLD.extraction_id;
            IF product.may_scrub(source_document)
                AND (to_jsonb(NEW)-'payload') IS NOT DISTINCT FROM (to_jsonb(OLD)-'payload')
                AND NEW.payload=(OLD.payload || '{"values":{}}'::jsonb) THEN RETURN NEW; END IF;
        END IF;
    END IF;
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
