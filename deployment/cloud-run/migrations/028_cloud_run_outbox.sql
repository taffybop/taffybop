-- Cloud Run candidate only: not part of the local application's frozen 001-027
-- migration directory. Apply explicitly at a reviewed cloud cutover. No backfill,
-- provider requests, authority grants, task creation or work completion occurs.
CREATE TABLE product.cloud_run_outbox (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    entity_kind text NOT NULL CHECK (entity_kind IN ('parse', 'extraction', 'process')),
    entity_id uuid NOT NULL,
    reason text NOT NULL CHECK (reason IN ('state_changed', 'explicit', 'continuation')),
    parent_id uuid UNIQUE REFERENCES product.cloud_run_outbox(id),
    depth smallint NOT NULL DEFAULT 0 CHECK (depth BETWEEN 0 AND 256),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    delivery_state text NOT NULL DEFAULT 'pending'
        CHECK (delivery_state IN ('pending', 'leased', 'task_accepted', 'exhausted')),
    attempts smallint NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 8),
    claim_token uuid,
    lease_until timestamptz,
    accepted_at timestamptz,
    last_error text CHECK (last_error IN ('retryable', 'transport_unknown', 'rejected', 'lease_expired')),
    CHECK ((reason = 'continuation') = (parent_id IS NOT NULL)),
    CHECK ((parent_id IS NULL) = (depth = 0)),
    CHECK ((delivery_state = 'leased') = (claim_token IS NOT NULL)),
    CHECK ((claim_token IS NULL) = (lease_until IS NULL)),
    CHECK ((delivery_state = 'task_accepted') = (accepted_at IS NOT NULL)),
    CHECK (delivery_state NOT IN ('leased', 'task_accepted', 'exhausted') OR attempts > 0)
);
CREATE INDEX cloud_run_outbox_pending ON product.cloud_run_outbox(available_at, created_at, id)
    WHERE delivery_state = 'pending';
CREATE INDEX cloud_run_outbox_expired_lease ON product.cloud_run_outbox(lease_until, id)
    WHERE delivery_state = 'leased';

CREATE FUNCTION product.protect_cloud_run_notification() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    parent product.cloud_run_outbox%ROWTYPE;
    exists_entity boolean;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'notification history cannot be deleted' USING ERRCODE = '23514';
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF ROW(NEW.id, NEW.entity_kind, NEW.entity_id, NEW.reason, NEW.parent_id, NEW.depth, NEW.created_at)
           IS DISTINCT FROM
           ROW(OLD.id, OLD.entity_kind, OLD.entity_id, OLD.reason, OLD.parent_id, OLD.depth, OLD.created_at)
           OR NEW.attempts < OLD.attempts
           OR OLD.delivery_state IN ('task_accepted', 'exhausted') THEN
            RAISE EXCEPTION 'notification identity and terminal delivery are immutable' USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.entity_kind = 'parse' THEN
        SELECT EXISTS(SELECT 1 FROM product.jobs WHERE id=NEW.entity_id) INTO exists_entity;
    ELSIF NEW.entity_kind = 'extraction' THEN
        SELECT EXISTS(SELECT 1 FROM product.extractions WHERE id=NEW.entity_id) INTO exists_entity;
    ELSE
        SELECT EXISTS(SELECT 1 FROM product.document_processes WHERE id=NEW.entity_id) INTO exists_entity;
    END IF;
    IF NOT exists_entity THEN
        RAISE EXCEPTION 'notification requires existing durable work' USING ERRCODE = '23514';
    END IF;
    IF NEW.parent_id IS NOT NULL THEN
        SELECT * INTO parent FROM product.cloud_run_outbox WHERE id=NEW.parent_id;
        IF NOT FOUND OR ROW(NEW.entity_kind, NEW.entity_id, NEW.depth)
           IS DISTINCT FROM ROW(parent.entity_kind, parent.entity_id, parent.depth + 1) THEN
            RAISE EXCEPTION 'continuation must preserve its parent work binding' USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER cloud_run_notification_guard BEFORE INSERT OR UPDATE OR DELETE
    ON product.cloud_run_outbox FOR EACH ROW EXECUTE FUNCTION product.protect_cloud_run_notification();

CREATE FUNCTION product.notify_cloud_run_work() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    kind text;
    changed boolean;
BEGIN
    changed := TG_OP = 'INSERT';
    IF TG_OP = 'UPDATE' THEN
        changed := NEW.payload->>'status' IS DISTINCT FROM OLD.payload->>'status';
        IF TG_TABLE_NAME = 'document_processes' THEN
            changed := changed OR
                ROW(NEW.payload->'stage', NEW.payload->'parse_job_id', NEW.payload->'parse_result_id', NEW.payload->'extraction_id')
                IS DISTINCT FROM
                ROW(OLD.payload->'stage', OLD.payload->'parse_job_id', OLD.payload->'parse_result_id', OLD.payload->'extraction_id');
        END IF;
    END IF;
    IF changed THEN
        kind := CASE TG_TABLE_NAME WHEN 'jobs' THEN 'parse'
                  WHEN 'extractions' THEN 'extraction' ELSE 'process' END;
        -- No owner, filename, document content, settings or provider payload.
        INSERT INTO product.cloud_run_outbox(entity_kind, entity_id, reason)
            VALUES (kind, NEW.id, 'state_changed');
    END IF;
    RETURN NULL;
END;
$$;
CREATE TRIGGER cloud_run_parse_notification AFTER INSERT OR UPDATE ON product.jobs
    FOR EACH ROW EXECUTE FUNCTION product.notify_cloud_run_work();
CREATE TRIGGER cloud_run_extraction_notification AFTER INSERT OR UPDATE ON product.extractions
    FOR EACH ROW EXECUTE FUNCTION product.notify_cloud_run_work();
CREATE TRIGGER cloud_run_process_notification AFTER INSERT OR UPDATE ON product.document_processes
    FOR EACH ROW EXECUTE FUNCTION product.notify_cloud_run_work();
