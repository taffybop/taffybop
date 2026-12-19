-- Explicit stopped-source cutover only. A schema install alone authorizes no writer.
CREATE TABLE product.cloud_run_deployment (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    config_sha256 text NOT NULL CHECK (config_sha256 ~ '^[0-9a-f]{64}$'),
    ledger_id uuid NOT NULL,
    ready_manifest_sha256 text NOT NULL CHECK (ready_manifest_sha256 ~ '^[0-9a-f]{64}$'),
    active boolean NOT NULL DEFAULT false
);

ALTER TABLE product.cloud_run_outbox
    ADD COLUMN sequence_no bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    ADD COLUMN run_after timestamptz,
    ADD COLUMN repairs smallint NOT NULL DEFAULT 0 CHECK (repairs BETWEEN 0 AND 3);
-- Both migrations must be installed together, before any notification exists.
ALTER TABLE product.cloud_run_outbox ALTER COLUMN run_after SET NOT NULL;
CREATE INDEX cloud_run_target_latest
    ON product.cloud_run_outbox(entity_kind,entity_id,sequence_no DESC);
CREATE INDEX cloud_run_accepted_watch ON product.cloud_run_outbox(accepted_at,id)
    WHERE delivery_state='task_accepted' AND repairs<3 AND depth<256;

CREATE TABLE product.cloud_run_consumptions (
    event_id uuid PRIMARY KEY REFERENCES product.cloud_run_outbox(id),
    consumed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    outcome text NOT NULL CHECK (outcome IN ('handled','superseded','continued','repaired'))
);

CREATE FUNCTION product.protect_cloud_execution() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_TABLE_NAME = 'cloud_run_consumptions' THEN
        RAISE EXCEPTION 'delivery history is immutable' USING ERRCODE = '23514';
    ELSIF TG_OP = 'INSERT' THEN
        NEW.run_after := NEW.available_at;
    ELSIF ROW(NEW.sequence_no, NEW.run_after, NEW.repairs)
            IS DISTINCT FROM ROW(OLD.sequence_no, OLD.run_after, OLD.repairs) THEN
        RAISE EXCEPTION 'execution schedule is immutable' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER cloud_run_schedule_guard BEFORE INSERT OR UPDATE ON product.cloud_run_outbox
    FOR EACH ROW EXECUTE FUNCTION product.protect_cloud_execution();
CREATE TRIGGER cloud_run_consumption_guard BEFORE UPDATE OR DELETE ON product.cloud_run_consumptions
    FOR EACH ROW EXECUTE FUNCTION product.protect_cloud_execution();
