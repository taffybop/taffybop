-- Preserve all original policies, outcomes, halts and full reservations. This is
-- an operator-only overlay for one precisely evidenced pre-migration decoder bug.
CREATE TABLE product.operational_halt_events (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 policy_id uuid NOT NULL REFERENCES product.operational_provider_policies(id),
 reason text NOT NULL,
 legacy boolean NOT NULL DEFAULT false,
 created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
INSERT INTO product.operational_halt_events(policy_id,reason,legacy,created_at)
 SELECT policy_id,reason,true,created_at FROM product.operational_provider_halts;
CREATE UNIQUE INDEX operational_one_legacy_event ON product.operational_halt_events(policy_id) WHERE legacy;
CREATE TRIGGER operational_halt_event_immutable BEFORE UPDATE OR DELETE ON product.operational_halt_events
 FOR EACH ROW EXECUTE FUNCTION product.protect_test_allowance();
CREATE FUNCTION product.record_operational_halt_attempt() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 PERFORM pg_advisory_xact_lock(729041,120);
 INSERT INTO product.operational_halt_events(policy_id,reason) VALUES(NEW.policy_id,NEW.reason);
 RETURN NEW;
END; $$;
-- BEFORE INSERT also executes for an attempted INSERT ... ON CONFLICT DO NOTHING.
CREATE TRIGGER operational_halt_attempt BEFORE INSERT ON product.operational_provider_halts
 FOR EACH ROW EXECUTE FUNCTION product.record_operational_halt_attempt();

CREATE TABLE product.operational_usage_reconciliations (
 operation_id uuid PRIMARY KEY REFERENCES product.operational_provider_reservations(operation_id),
 policy_id uuid NOT NULL REFERENCES product.operational_provider_policies(id),
 legacy_event_id bigint NOT NULL UNIQUE REFERENCES product.operational_halt_events(id),
 raw_sha256 text NOT NULL CHECK(raw_sha256 ~ '^[0-9a-f]{64}$'),
 input_tokens integer NOT NULL CHECK(input_tokens>0),
 output_tokens integer NOT NULL CHECK(output_tokens>0),
 estimated_cost_inr numeric(20,9) NOT NULL CHECK(estimated_cost_inr>0),
 price_version text NOT NULL,
 operator_reference text NOT NULL CHECK(length(operator_reference) BETWEEN 8 AND 200),
 evidence_sha256 text NOT NULL CHECK(evidence_sha256 ~ '^[0-9a-f]{64}$'),
 proposal_sha256 text NOT NULL CHECK(proposal_sha256 ~ '^[0-9a-f]{64}$'),
 snapshot jsonb NOT NULL,
 created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TRIGGER operational_usage_reconciliation_immutable BEFORE UPDATE OR DELETE ON product.operational_usage_reconciliations
 FOR EACH ROW EXECUTE FUNCTION product.protect_test_allowance();

CREATE FUNCTION product.operational_recovery_snapshot(p_id uuid,op_id uuid) RETURNS jsonb LANGUAGE sql STABLE AS $$
 SELECT jsonb_build_object(
 'policy',(SELECT to_jsonb(p) FROM product.operational_provider_policies p WHERE p.id=p_id),
 'reservations',coalesce((SELECT jsonb_agg(to_jsonb(r) ORDER BY r.operation_id) FROM product.operational_provider_reservations r WHERE r.policy_id=p_id),'[]'::jsonb),
 'outcomes',coalesce((SELECT jsonb_agg(to_jsonb(o) ORDER BY o.operation_id) FROM product.operational_provider_outcomes o JOIN product.operational_provider_reservations r USING(operation_id) WHERE r.policy_id=p_id),'[]'::jsonb),
 'events',coalesce((SELECT jsonb_agg(to_jsonb(e) ORDER BY e.id) FROM product.operational_halt_events e WHERE e.policy_id=p_id),'[]'::jsonb),
 'run',(SELECT to_jsonb(e) FROM product.extractions e WHERE e.id=op_id),
 'artifact',(SELECT to_jsonb(a) FROM product.artifacts a JOIN product.extractions e ON (a.owner_key,a.id)=(e.owner_key,e.raw_artifact_id) WHERE e.id=op_id),
 'provider_reservation',(SELECT to_jsonb(r) FROM product.extraction_provider_reservations r WHERE r.run_id=op_id),
 'provider_outcome',(SELECT to_jsonb(o) FROM product.extraction_provider_outcomes o WHERE o.run_id=op_id),
 'dispatch',(SELECT to_jsonb(d) FROM product.extraction_transport_dispatches d WHERE d.run_id=op_id),
 'authorization',(SELECT to_jsonb(a) FROM product.extraction_transport_authorizations a JOIN product.extraction_provider_reservations r ON r.authorization_id=a.id WHERE r.run_id=op_id),
 'budget',(SELECT to_jsonb(b) FROM product.extraction_provider_budgets b JOIN product.extraction_provider_reservations r USING(authorization_id) WHERE r.run_id=op_id));
$$;

CREATE FUNCTION product.check_operational_usage_reconciliation() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE p product.operational_provider_policies%ROWTYPE; r product.operational_provider_reservations%ROWTYPE;
 o product.operational_provider_outcomes%ROWTYPE; e product.extractions%ROWTYPE;
 b product.extraction_provider_reservations%ROWTYPE; x product.extraction_provider_outcomes%ROWTYPE;
 h product.operational_halt_events%ROWTYPE; a product.artifacts%ROWTYPE; expected numeric;
BEGIN
 PERFORM pg_advisory_xact_lock(729041,103);
 PERFORM pg_advisory_xact_lock(729041,107);
 PERFORM pg_advisory_xact_lock(729041,120);
 SELECT * INTO p FROM product.operational_provider_policies WHERE id=NEW.policy_id;
 SELECT * INTO r FROM product.operational_provider_reservations WHERE operation_id=NEW.operation_id;
 SELECT * INTO o FROM product.operational_provider_outcomes WHERE operation_id=NEW.operation_id;
 SELECT * INTO e FROM product.extractions WHERE id=NEW.operation_id;
 SELECT * INTO b FROM product.extraction_provider_reservations WHERE run_id=NEW.operation_id;
 SELECT * INTO x FROM product.extraction_provider_outcomes WHERE run_id=NEW.operation_id;
 SELECT * INTO h FROM product.operational_halt_events WHERE id=NEW.legacy_event_id;
 SELECT * INTO a FROM product.artifacts WHERE (owner_key,id)=(e.owner_key,e.raw_artifact_id);
 expected := ((CASE e.payload->'settings'->>'model' WHEN 'gemma4' THEN 35 WHEN 'sarvam-105b' THEN 10 END)*NEW.input_tokens
  +(CASE e.payload->'settings'->>'model' WHEN 'gemma4' THEN 90 WHEN 'sarvam-105b' THEN 25 END)*NEW.output_tokens)::numeric/1000000;
 IF p.provider IS DISTINCT FROM 'sarvam' OR r.policy_id IS DISTINCT FROM p.id OR r.owner_key IS DISTINCT FROM e.owner_key
 OR (p.payload->>'valid_until')::timestamptz<=clock_timestamp()
 OR o.status IS DISTINCT FROM 'unknown' OR o.actual_amount IS NOT NULL OR o.halt_reason IS DISTINCT FROM 'provider_dispatch_unknown'
 OR o.reason IS DISTINCT FROM 'extraction_incomplete_response'
 OR e.payload->>'status' IS DISTINCT FROM 'failed' OR e.payload->'issues' IS DISTINCT FROM '["extraction_incomplete_response"]'::jsonb
 OR e.payload->'settings'->>'provider' IS DISTINCT FROM 'sarvam'
 OR e.payload->>'provider_model' IS DISTINCT FROM e.payload->'settings'->>'model'
 OR (e.payload->'usage'->>'input_tokens')::integer IS DISTINCT FROM NEW.input_tokens
 OR (e.payload->'usage'->>'output_tokens')::integer IS DISTINCT FROM NEW.output_tokens
 OR e.payload->'usage'->>'estimate_price_version' IS NOT NULL
 OR x.result_status IS DISTINCT FROM 'failed' OR x.actual_estimated_cost_inr IS NOT NULL
 OR x.halt_reason IS DISTINCT FROM 'extraction_incomplete_response'
 OR x.input_tokens IS DISTINCT FROM NEW.input_tokens OR x.output_tokens IS DISTINCT FROM NEW.output_tokens
 OR a.sha256 IS DISTINCT FROM NEW.raw_sha256
 OR NOT EXISTS(SELECT 1 FROM product.documents d WHERE (d.owner_key,d.id)=(e.owner_key,e.document_id) AND d.state='active' AND (d.expires_at IS NULL OR d.expires_at>clock_timestamp()))
 OR b.request_sha256 IS DISTINCT FROM r.request_sha256 OR b.reserved_estimated_cost_inr IS DISTINCT FROM r.reserved_amount
 OR NEW.input_tokens>b.input_token_limit OR NEW.output_tokens>b.output_token_limit
 OR expected IS NULL OR NEW.estimated_cost_inr IS DISTINCT FROM expected OR expected>r.reserved_amount
 OR NEW.price_version IS DISTINCT FROM 'sarvam-public-inr-2026-11-17/1'
 OR h.legacy IS DISTINCT FROM true OR h.policy_id IS DISTINCT FROM p.id OR h.reason IS DISTINCT FROM 'provider_dispatch_unknown'
 OR NOT EXISTS(SELECT 1 FROM product.operational_provider_halts WHERE policy_id=p.id AND reason=h.reason)
 OR EXISTS(SELECT 1 FROM product.operational_halt_events WHERE policy_id=p.id AND id<>h.id)
 OR EXISTS(SELECT 1 FROM product.operational_provider_reservations r2 LEFT JOIN product.operational_provider_outcomes o2 USING(operation_id)
  WHERE r2.policy_id=p.id AND r2.operation_id<>r.operation_id AND (o2.operation_id IS NULL OR o2.halt_reason IS NOT NULL OR o2.actual_amount IS NULL OR o2.actual_amount>r2.reserved_amount))
 OR EXISTS(SELECT 1 FROM product.extractions WHERE payload->'settings'->>'provider'='sarvam' AND payload->>'status' IN ('extracting','submission_unknown'))
 OR NOT EXISTS(SELECT 1 FROM product.extraction_transport_dispatches d WHERE d.run_id=e.id AND d.request_sha256=r.request_sha256)
 OR NOT EXISTS(SELECT 1 FROM product.extraction_provider_budgets z WHERE z.authorization_id=b.authorization_id
  AND z.account_evidence->>'operational_policy_id'=p.id::text AND z.account_evidence->>'credential_sha256'=p.credential_sha256)
 OR NEW.snapshot IS DISTINCT FROM product.operational_recovery_snapshot(p.id,r.operation_id)
 THEN RAISE EXCEPTION 'usage reconciliation is not the exact evidenced legacy decoder failure' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END; $$;
CREATE TRIGGER operational_usage_reconciliation_valid BEFORE INSERT ON product.operational_usage_reconciliations
 FOR EACH ROW EXECUTE FUNCTION product.check_operational_usage_reconciliation();

CREATE FUNCTION product.operational_effective_halt(p_id uuid) RETURNS text LANGUAGE sql STABLE AS $$
 SELECT CASE
 WHEN EXISTS(SELECT 1 FROM product.operational_halt_events h WHERE h.policy_id=p_id
   AND NOT EXISTS(SELECT 1 FROM product.operational_usage_reconciliations q WHERE q.legacy_event_id=h.id AND q.policy_id=p_id AND h.legacy))
 THEN coalesce((SELECT h.reason FROM product.operational_halt_events h WHERE h.policy_id=p_id
   AND NOT EXISTS(SELECT 1 FROM product.operational_usage_reconciliations q WHERE q.legacy_event_id=h.id AND q.policy_id=p_id AND h.legacy) ORDER BY h.id LIMIT 1),'provider_usage_unknown')
 WHEN EXISTS(SELECT 1 FROM product.operational_provider_halts h WHERE h.policy_id=p_id)
   AND NOT EXISTS(SELECT 1 FROM product.operational_usage_reconciliations q WHERE q.policy_id=p_id)
 THEN (SELECT reason FROM product.operational_provider_halts WHERE policy_id=p_id)
 WHEN EXISTS(SELECT 1 FROM product.operational_provider_reservations r JOIN product.operational_provider_outcomes o USING(operation_id)
  WHERE r.policy_id=p_id AND (o.halt_reason IS NOT NULL OR o.actual_amount IS NULL OR o.actual_amount>r.reserved_amount)
  AND NOT EXISTS(SELECT 1 FROM product.operational_usage_reconciliations q WHERE q.operation_id=r.operation_id AND q.policy_id=p_id))
 THEN 'provider_usage_unknown'
 WHEN EXISTS(SELECT 1 FROM product.operational_usage_reconciliations q WHERE q.policy_id=p_id)
 AND EXISTS(SELECT 1 FROM product.operational_provider_reservations r
  LEFT JOIN product.operational_provider_outcomes o USING(operation_id)
  WHERE r.policy_id=p_id AND o.operation_id IS NULL AND NOT EXISTS(
   SELECT 1 FROM product.extractions e JOIN product.extraction_transport_authorizations a ON a.owner_key=e.owner_key
   JOIN product.extraction_provider_budgets b ON b.authorization_id=a.id
   WHERE e.id=r.operation_id AND e.owner_key=r.owner_key AND e.payload->'settings'->>'provider'='sarvam'
   AND e.payload->>'status'='extracting' AND e.lease_until>clock_timestamp()
   AND b.account_evidence->>'operational_policy_id'=p_id::text
   AND b.payload->'run_ids' @> jsonb_build_array(e.id::text)
   AND b.payload->'settings'=e.payload->'settings'))
 THEN 'provider_dispatch_unknown'
 ELSE NULL END;
$$;
-- Replace only the shared halt check in the three original admission guards.
DO $$ DECLARE f text; definition text; before text; after text;
BEGIN
 FOREACH f IN ARRAY ARRAY['check_operational_reservation','check_standing_parse_authority','check_standing_extraction_budget'] LOOP
  SELECT pg_get_functiondef(('product.'||f||'()')::regprocedure) INTO definition;
  before := CASE f WHEN 'check_operational_reservation' THEN 'EXISTS(SELECT 1 FROM product.operational_provider_halts WHERE policy_id=p.id)'
    WHEN 'check_standing_parse_authority' THEN 'EXISTS(SELECT 1 FROM product.operational_provider_halts WHERE policy_id=(a->>''operational_policy_id'')::uuid)'
    ELSE 'EXISTS(SELECT 1 FROM product.operational_provider_halts WHERE policy_id=(e->>''operational_policy_id'')::uuid)' END;
  after := CASE f WHEN 'check_operational_reservation' THEN 'product.operational_effective_halt(p.id) IS NOT NULL'
    WHEN 'check_standing_parse_authority' THEN 'product.operational_effective_halt((a->>''operational_policy_id'')::uuid) IS NOT NULL'
    ELSE 'product.operational_effective_halt((e->>''operational_policy_id'')::uuid) IS NOT NULL' END;
  IF strpos(definition,before)=0 THEN RAISE EXCEPTION 'Expected frozen operational halt guard missing'; END IF;
  EXECUTE replace(definition,before,after);
 END LOOP;
END; $$;
