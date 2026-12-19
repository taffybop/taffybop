-- One reviewed public-origin cutover and its pre-pinned fallback. This migration
-- changes no deployment or spending authority on its own. The original account
-- and window rows, including deadlines and committed-at-start, stay immutable.
CREATE TABLE product.cloud_domain_transitions (
    is_fallback boolean PRIMARY KEY,
    source_sha256 text NOT NULL UNIQUE CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    target_sha256 text NOT NULL UNIQUE CHECK (target_sha256 ~ '^[0-9a-f]{64}$'),
    fallback_sha256 text NOT NULL CHECK (fallback_sha256 ~ '^[0-9a-f]{64}$'),
    review_sha256 text NOT NULL UNIQUE CHECK (review_sha256 ~ '^[0-9a-f]{64}$'),
    ledger_id uuid NOT NULL,
    ready_manifest_sha256 text NOT NULL CHECK (ready_manifest_sha256 ~ '^[0-9a-f]{64}$'),
    llama_window uuid NOT NULL REFERENCES product.cloud_provider_windows(id),
    llama_approval text NOT NULL,
    sarvam_window uuid NOT NULL REFERENCES product.cloud_provider_windows(id),
    sarvam_approval text NOT NULL,
    switched_at timestamptz NOT NULL,
    CHECK (llama_window<>sarvam_window AND source_sha256<>target_sha256
        AND source_sha256<>fallback_sha256 AND is_fallback=(target_sha256=fallback_sha256))
);
CREATE TRIGGER cloud_domain_history_immutable BEFORE UPDATE OR DELETE ON product.cloud_domain_transitions
    FOR EACH ROW EXECUTE FUNCTION product.protect_test_allowance();

-- Serialise with the deployment's shared request guards, the provider ledger
-- and the task worker. No successor can be attached to a different approval.
CREATE FUNCTION product.check_cloud_domain_transition() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE first_move product.cloud_domain_transitions%ROWTYPE; original text;
BEGIN
    PERFORM pg_advisory_xact_lock(729041,102);
    PERFORM 1 FROM product.cloud_run_deployment d JOIN product.deletion_ledger_binding b
        ON b.singleton AND b.ledger_id=d.ledger_id
        WHERE d.singleton AND d.active AND d.config_sha256=NEW.source_sha256
          AND d.ledger_id=NEW.ledger_id AND d.ready_manifest_sha256=NEW.ready_manifest_sha256
        FOR UPDATE OF d,b;
    IF NOT FOUND THEN RAISE EXCEPTION 'Different active Cloud Run deployment' USING ERRCODE='23514'; END IF;
    PERFORM pg_advisory_xact_lock(729041,142);
    PERFORM pg_advisory_xact_lock(729041,120);
    LOCK TABLE product.jobs, product.extractions, product.document_processes,
        product.worker_executions, product.cloud_run_outbox, product.cloud_run_consumptions,
        product.operational_provider_reservations, product.operational_provider_outcomes,
        product.cloud_provider_windows IN SHARE ROW EXCLUSIVE MODE;
    SELECT * INTO first_move FROM product.cloud_domain_transitions WHERE NOT is_fallback;
    IF FOUND IS DISTINCT FROM NEW.is_fallback OR (NEW.is_fallback AND
       ROW(first_move.target_sha256,first_move.fallback_sha256,first_move.ledger_id,first_move.ready_manifest_sha256,
           first_move.llama_window,first_move.llama_approval,first_move.sarvam_window,first_move.sarvam_approval)
       IS DISTINCT FROM
       ROW(NEW.source_sha256,NEW.target_sha256,NEW.ledger_id,NEW.ready_manifest_sha256,
           NEW.llama_window,NEW.llama_approval,NEW.sarvam_window,NEW.sarvam_approval))
    THEN RAISE EXCEPTION 'Unexpected Cloud Run transition' USING ERRCODE='23514'; END IF;
    original := coalesce(first_move.source_sha256,NEW.source_sha256);
    NEW.switched_at := clock_timestamp();
    IF (SELECT count(*) FROM product.cloud_provider_windows)<>2 OR
       (SELECT count(*) FROM product.cloud_provider_windows w
        JOIN product.operational_provider_policies p ON p.id=w.policy_id AND p.manifest_sha256=w.policy_sha256
        WHERE w.config_sha256=original AND (
             (p.provider='llamaparse' AND w.id=NEW.llama_window AND w.approval_sha256=NEW.llama_approval)
          OR (p.provider='sarvam' AND w.id=NEW.sarvam_window AND w.approval_sha256=NEW.sarvam_approval))
        AND w.starts_at<=NEW.switched_at AND (NEW.is_fallback OR
            (w.valid_until>NEW.switched_at AND product.operational_effective_halt(p.id) IS NULL)))<>2
       OR EXISTS (SELECT 1 FROM product.jobs WHERE payload->>'status' NOT IN ('succeeded','failed','cancelled'))
       OR EXISTS (SELECT 1 FROM product.extractions WHERE payload->>'status' NOT IN ('succeeded','needs_review','failed')
                   AND NOT product.extraction_disconnect_resolved(id))
       OR EXISTS (SELECT 1 FROM product.document_processes WHERE payload->>'status' NOT IN ('succeeded','needs_review','failed')
                   AND NOT product.extraction_disconnect_resolved((payload->>'extraction_id')::uuid))
       OR EXISTS (SELECT 1 FROM product.worker_executions WHERE capacity_slot IS NOT NULL)
       OR EXISTS (SELECT 1 FROM product.operational_provider_reservations r
                   LEFT JOIN product.operational_provider_outcomes o USING(operation_id) WHERE o.operation_id IS NULL)
       OR EXISTS (SELECT 1 FROM product.cloud_run_outbox o
                   LEFT JOIN product.cloud_run_consumptions c ON c.event_id=o.id WHERE c.event_id IS NULL)
    THEN RAISE EXCEPTION 'Cloud Run transition requires the approved pair and drained work' USING ERRCODE='23514'; END IF;
    RETURN NEW;
END; $$;
CREATE TRIGGER cloud_domain_transition_valid BEFORE INSERT ON product.cloud_domain_transitions
    FOR EACH ROW EXECUTE FUNCTION product.check_cloud_domain_transition();

-- No change of the singleton without an actual inserted receipt. In particular
-- INSERT ... ON CONFLICT DO NOTHING must never change the pin.
CREATE FUNCTION product.apply_cloud_domain_transition() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE product.cloud_run_deployment SET config_sha256=NEW.target_sha256
        WHERE singleton AND active AND config_sha256=NEW.source_sha256 AND ledger_id=NEW.ledger_id
          AND ready_manifest_sha256=NEW.ready_manifest_sha256;
    IF NOT FOUND THEN RAISE EXCEPTION 'Cloud Run transition fence lost' USING ERRCODE='23514'; END IF;
    RETURN NEW;
END; $$;
CREATE TRIGGER cloud_domain_transition_applied AFTER INSERT ON product.cloud_domain_transitions
    FOR EACH ROW EXECUTE FUNCTION product.apply_cloud_domain_transition();

CREATE FUNCTION product.protect_cloud_domain_pin() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE latest product.cloud_domain_transitions%ROWTYPE;
BEGIN
    SELECT * INTO latest FROM product.cloud_domain_transitions ORDER BY is_fallback DESC LIMIT 1;
    IF FOUND AND (TG_OP='DELETE' OR ROW(NEW.config_sha256,NEW.ledger_id,NEW.ready_manifest_sha256)
                     IS DISTINCT FROM ROW(latest.target_sha256,latest.ledger_id,latest.ready_manifest_sha256))
    THEN RAISE EXCEPTION 'Deployment differs from latest Cloud Run receipt' USING ERRCODE='23514'; END IF;
    IF TG_OP='DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END; $$;
CREATE TRIGGER cloud_domain_pin_guard BEFORE UPDATE OR DELETE ON product.cloud_run_deployment
    FOR EACH ROW EXECUTE FUNCTION product.protect_cloud_domain_pin();

-- For new independent approvals retain 030's exact config match. Only the two
-- original immutable window IDs may follow their one recorded transition pair.
CREATE FUNCTION product.cloud_window_bound(w product.cloud_provider_windows, d product.cloud_run_deployment)
RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT d.singleton AND d.active AND (w.config_sha256=d.config_sha256 OR EXISTS (
        SELECT 1 FROM product.cloud_domain_transitions initial
        JOIN product.cloud_domain_transitions t ON t.target_sha256=d.config_sha256
        WHERE NOT initial.is_fallback AND initial.source_sha256=w.config_sha256
          AND t.ledger_id=d.ledger_id AND t.ready_manifest_sha256=d.ready_manifest_sha256
          AND ((t.llama_window=w.id AND t.llama_approval=w.approval_sha256)
            OR (t.sarvam_window=w.id AND t.sarvam_approval=w.approval_sha256))))
$$;

-- Preserve the remainder of both frozen 030 checks verbatim.
DO $$ DECLARE f text; definition text; original text; replacement text;
BEGIN
 FOREACH f IN ARRAY ARRAY['cloud_policy_payload(uuid)','check_cloud_reservation_limit()'] LOOP
  SELECT pg_get_functiondef(('product.'||f)::regprocedure) INTO definition;
  IF f='cloud_policy_payload(uuid)' THEN
    original := 'd.singleton AND d.active AND d.config_sha256=w.config_sha256';
    replacement := 'product.cloud_window_bound(w,d)';
  ELSE
    original := 'FROM product.cloud_run_deployment WHERE singleton AND active
                   AND config_sha256=w.config_sha256';
    replacement := 'FROM product.cloud_run_deployment d WHERE product.cloud_window_bound(w,d)';
  END IF;
  IF cardinality(string_to_array(definition,original))<>2 THEN
    RAISE EXCEPTION 'Unexpected frozen Cloud Run check in %',f;
  END IF;
  EXECUTE replace(definition,original,replacement);
 END LOOP;
END; $$;
