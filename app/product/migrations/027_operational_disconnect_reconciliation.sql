-- Operator-attested provider log correlation, not a response, retry or refund.
-- Original unknown run, outcomes, dispatch, events and reservations stay intact.
CREATE TABLE product.operational_disconnect_reconciliations (
 operation_id uuid PRIMARY KEY REFERENCES product.operational_provider_reservations(operation_id),
 policy_id uuid NOT NULL REFERENCES product.operational_provider_policies(id),
 event_ids bigint[] NOT NULL CHECK(cardinality(event_ids)=2),
 provider_request_id text NOT NULL UNIQUE CHECK(provider_request_id ~ '^[0-9]{8}_[0-9a-f-]{36}$'),
 provider_started_at timestamptz NOT NULL,
 api_key_display_name text NOT NULL CHECK(length(api_key_display_name) BETWEEN 1 AND 200),
 reported_status integer NOT NULL CHECK(reported_status=499),
 reported_error text NOT NULL CHECK(reported_error='client_disconnected'),
 reported_input_tokens integer NOT NULL CHECK(reported_input_tokens=0),
 reported_output_tokens integer NOT NULL CHECK(reported_output_tokens=0),
 reported_duration_ms integer NOT NULL CHECK(reported_duration_ms BETWEEN 59000 AND 61000),
 correlation_kind text NOT NULL CHECK(correlation_kind='operator_time_key_model_with_prior_response_no_body_hash'),
 csv_sha256 text NOT NULL CHECK(csv_sha256 ~ '^[0-9a-f]{64}$'),
 evidence_sha256 text NOT NULL CHECK(evidence_sha256 ~ '^[0-9a-f]{64}$'),
 proposal_sha256 text NOT NULL CHECK(proposal_sha256 ~ '^[0-9a-f]{64}$'),
 operator_reference text NOT NULL CHECK(length(operator_reference) BETWEEN 8 AND 200),
 snapshot jsonb NOT NULL,
 created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TRIGGER operational_disconnect_reconciliation_immutable BEFORE UPDATE OR DELETE
 ON product.operational_disconnect_reconciliations FOR EACH ROW EXECUTE FUNCTION product.protect_test_allowance();

CREATE FUNCTION product.extraction_disconnect_resolved(op_id uuid) RETURNS boolean LANGUAGE sql STABLE AS $$
 SELECT EXISTS(SELECT 1 FROM product.operational_disconnect_reconciliations WHERE operation_id=op_id);
$$;

CREATE FUNCTION product.operational_disconnect_snapshot(p_id uuid,op_id uuid) RETURNS jsonb LANGUAGE sql STABLE AS $$
 SELECT product.operational_recovery_snapshot(p_id,op_id) || jsonb_build_object(
 'legacy_reconciliations',coalesce((SELECT jsonb_agg(to_jsonb(q) ORDER BY q.operation_id)
   FROM product.operational_usage_reconciliations q WHERE q.policy_id=p_id),'[]'::jsonb),
 'disconnect_reconciliations',coalesce((SELECT jsonb_agg(to_jsonb(q) ORDER BY q.operation_id)
   FROM product.operational_disconnect_reconciliations q WHERE q.policy_id=p_id),'[]'::jsonb),
 'prior_correlations',coalesce((SELECT jsonb_agg(jsonb_build_object('operation_id',q.operation_id,
   'model',e.payload->'settings'->>'model','issued_at',d.issued_at,
   'input_tokens',q.input_tokens,'output_tokens',q.output_tokens) ORDER BY q.operation_id)
   FROM product.operational_usage_reconciliations q JOIN product.extractions e ON e.id=q.operation_id
   JOIN product.extraction_transport_dispatches d ON d.run_id=e.id WHERE q.policy_id=p_id),'[]'::jsonb),
 'other_unresolved_runs',coalesce((SELECT jsonb_agg(to_jsonb(e) ORDER BY e.id) FROM product.extractions e
   WHERE e.id<>op_id AND e.payload->>'status' IN ('extracting','submission_unknown')
   AND NOT product.extraction_disconnect_resolved(e.id)),'[]'::jsonb));
$$;

CREATE FUNCTION product.check_operational_disconnect_reconciliation() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE p product.operational_provider_policies%ROWTYPE; r product.operational_provider_reservations%ROWTYPE;
 o product.operational_provider_outcomes%ROWTYPE; e product.extractions%ROWTYPE;
 b product.extraction_provider_reservations%ROWTYPE; x product.extraction_provider_outcomes%ROWTYPE;
 d product.extraction_transport_dispatches%ROWTYPE; ids bigint[];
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
 SELECT * INTO d FROM product.extraction_transport_dispatches WHERE run_id=NEW.operation_id;
 SELECT array_agg(h.id ORDER BY h.id) INTO ids FROM product.operational_halt_events h WHERE h.policy_id=p.id
   AND NOT EXISTS(SELECT 1 FROM product.operational_usage_reconciliations q WHERE q.legacy_event_id=h.id AND q.policy_id=p.id AND h.legacy)
   AND NOT EXISTS(SELECT 1 FROM product.operational_disconnect_reconciliations q WHERE h.id=ANY(q.event_ids) AND q.policy_id=p.id);
 IF p.provider IS DISTINCT FROM 'sarvam' OR r.policy_id IS DISTINCT FROM p.id OR r.owner_key IS DISTINCT FROM e.owner_key
 OR (p.payload->>'valid_until')::timestamptz<=clock_timestamp()
 OR e.payload->>'status' IS DISTINCT FROM 'submission_unknown'
 OR e.payload->'issues' IS DISTINCT FROM '["extraction_submission_unknown"]'::jsonb
 OR e.payload->'settings'->>'provider' IS DISTINCT FROM 'sarvam'
 OR e.payload->'settings'->>'model' IS DISTINCT FROM 'gemma4'
 OR e.raw_artifact_id IS NOT NULL OR e.payload->'values' <> 'null'::jsonb
 OR e.payload->>'provider_model' IS NOT NULL
 OR e.payload->'usage'->>'input_tokens' IS NOT NULL OR e.payload->'usage'->>'output_tokens' IS NOT NULL
 OR e.payload->'usage'->>'estimated_cost_inr' IS NOT NULL OR e.payload->'usage'->>'estimate_price_version' IS NOT NULL
 OR o.status IS DISTINCT FROM 'unknown' OR o.actual_amount IS NOT NULL
 OR o.reason IS DISTINCT FROM 'extraction_submission_unknown' OR o.halt_reason IS DISTINCT FROM 'provider_dispatch_unknown'
 OR x.result_status IS DISTINCT FROM 'submission_unknown' OR x.actual_estimated_cost_inr IS NOT NULL
 OR x.halt_reason IS DISTINCT FROM 'extraction_submission_unknown'
 OR x.input_tokens IS NOT NULL OR x.output_tokens IS NOT NULL
 OR b.request_sha256 IS DISTINCT FROM r.request_sha256 OR d.request_sha256 IS DISTINCT FROM r.request_sha256
 OR b.reserved_estimated_cost_inr IS DISTINCT FROM r.reserved_amount
 OR b.authorization_id IS DISTINCT FROM d.authorization_id OR e.claim_token IS DISTINCT FROM d.claim_token
 OR abs(extract(epoch FROM NEW.provider_started_at-d.issued_at))>1
 OR (e.payload->>'updated_at')::timestamptz<d.issued_at + (NEW.reported_duration_ms/1000.0-5)*interval '1 second'
 OR (e.payload->>'updated_at')::timestamptz>d.issued_at + (NEW.reported_duration_ms/1000.0+15)*interval '1 second'
 OR NEW.event_ids IS DISTINCT FROM ids
 OR EXISTS(SELECT 1 FROM product.operational_halt_events h WHERE h.id=ANY(NEW.event_ids)
   AND (h.legacy OR h.policy_id<>p.id OR h.reason<>'provider_dispatch_unknown'
     OR h.created_at<d.issued_at OR h.created_at>(e.payload->>'updated_at')::timestamptz+interval '15 seconds'))
 OR NOT EXISTS(SELECT 1 FROM product.operational_provider_halts WHERE policy_id=p.id AND reason='provider_dispatch_unknown')
 OR NOT EXISTS(SELECT 1 FROM product.operational_usage_reconciliations WHERE policy_id=p.id)
 OR EXISTS(SELECT 1 FROM product.extractions e2 WHERE e2.id<>e.id AND e2.payload->>'status' IN ('extracting','submission_unknown')
   AND NOT product.extraction_disconnect_resolved(e2.id))
 OR EXISTS(SELECT 1 FROM product.operational_provider_reservations r2 LEFT JOIN product.operational_provider_outcomes o2 USING(operation_id)
   WHERE r2.policy_id=p.id AND r2.operation_id<>r.operation_id AND (o2.operation_id IS NULL OR o2.halt_reason IS NOT NULL OR o2.actual_amount IS NULL OR o2.actual_amount>r2.reserved_amount)
   AND NOT EXISTS(SELECT 1 FROM product.operational_usage_reconciliations q WHERE q.policy_id=p.id AND q.operation_id=r2.operation_id)
   AND NOT EXISTS(SELECT 1 FROM product.operational_disconnect_reconciliations q WHERE q.policy_id=p.id AND q.operation_id=r2.operation_id))
 OR NOT EXISTS(SELECT 1 FROM product.extraction_provider_budgets z WHERE z.authorization_id=b.authorization_id
   AND z.account_evidence->>'operational_policy_id'=p.id::text AND z.account_evidence->>'credential_sha256'=p.credential_sha256)
 OR NOT EXISTS(SELECT 1 FROM product.documents doc JOIN product.artifacts a ON (a.owner_key,a.id)=(doc.owner_key,doc.source_artifact_id)
   WHERE (doc.owner_key,doc.id)=(e.owner_key,e.document_id) AND doc.state='active'
   AND (doc.expires_at IS NULL OR doc.expires_at>clock_timestamp()) AND a.sha256=r.source_sha256)
 OR NEW.snapshot IS DISTINCT FROM product.operational_disconnect_snapshot(p.id,r.operation_id)
 THEN RAISE EXCEPTION 'disconnect reconciliation is not the exact correlated terminal provider log' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END; $$;
CREATE TRIGGER operational_disconnect_reconciliation_valid BEFORE INSERT ON product.operational_disconnect_reconciliations
 FOR EACH ROW EXECUTE FUNCTION product.check_operational_disconnect_reconciliation();

-- Both overlays cover explicit old event IDs only. Any later attempt still halts.
CREATE OR REPLACE FUNCTION product.operational_effective_halt(p_id uuid) RETURNS text LANGUAGE sql STABLE AS $$
 SELECT CASE
 WHEN EXISTS(SELECT 1 FROM product.operational_halt_events h WHERE h.policy_id=p_id
   AND NOT EXISTS(SELECT 1 FROM product.operational_usage_reconciliations q WHERE q.legacy_event_id=h.id AND q.policy_id=p_id AND h.legacy)
   AND NOT EXISTS(SELECT 1 FROM product.operational_disconnect_reconciliations q WHERE h.id=ANY(q.event_ids) AND q.policy_id=p_id))
 THEN coalesce((SELECT h.reason FROM product.operational_halt_events h WHERE h.policy_id=p_id
   AND NOT EXISTS(SELECT 1 FROM product.operational_usage_reconciliations q WHERE q.legacy_event_id=h.id AND q.policy_id=p_id AND h.legacy)
   AND NOT EXISTS(SELECT 1 FROM product.operational_disconnect_reconciliations q WHERE h.id=ANY(q.event_ids) AND q.policy_id=p_id)
   ORDER BY h.id LIMIT 1),'provider_usage_unknown')
 WHEN EXISTS(SELECT 1 FROM product.operational_provider_halts h WHERE h.policy_id=p_id)
   AND NOT EXISTS(SELECT 1 FROM product.operational_usage_reconciliations q WHERE q.policy_id=p_id)
   AND NOT EXISTS(SELECT 1 FROM product.operational_disconnect_reconciliations q WHERE q.policy_id=p_id)
 THEN (SELECT reason FROM product.operational_provider_halts WHERE policy_id=p_id)
 WHEN EXISTS(SELECT 1 FROM product.operational_provider_reservations r JOIN product.operational_provider_outcomes o USING(operation_id)
  WHERE r.policy_id=p_id AND (o.halt_reason IS NOT NULL OR o.actual_amount IS NULL OR o.actual_amount>r.reserved_amount)
  AND NOT EXISTS(SELECT 1 FROM product.operational_usage_reconciliations q WHERE q.operation_id=r.operation_id AND q.policy_id=p_id)
  AND NOT EXISTS(SELECT 1 FROM product.operational_disconnect_reconciliations q WHERE q.operation_id=r.operation_id AND q.policy_id=p_id))
 THEN 'provider_usage_unknown'
 WHEN (EXISTS(SELECT 1 FROM product.operational_usage_reconciliations q WHERE q.policy_id=p_id)
   OR EXISTS(SELECT 1 FROM product.operational_disconnect_reconciliations q WHERE q.policy_id=p_id))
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
