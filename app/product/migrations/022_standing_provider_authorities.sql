-- New standing account policy is opt-in. Historical finite policies are frozen.
ALTER TABLE product.parse_qualifications DROP CONSTRAINT parse_qualification_policy_v3;
ALTER TABLE product.parse_qualifications ADD CONSTRAINT parse_qualification_policy_v4
 CHECK (((payload->>'policy') IN ('hard-cumulative-100-credits-zero-paid/v1',
 'app-reserved-free-credits-zero-paid/v1','app-reserved-one-pdf-five-pages-zero-paid/v1',
 'standing-free-account-exact-job/v1')) IS TRUE);

CREATE FUNCTION product.valid_standing_parse_shape(a jsonb) RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
 SELECT (a ?& ARRAY['operational_policy_id','source_sha256','account_observed_at',
 'account_condition_reference','account_condition_evidence_sha256']
 AND NOT(a ?| ARRAY['billing_assurance_reference','billing_assurance_evidence_sha256'])
 AND (a->>'source_sha256') ~ '^[0-9a-f]{64}$'
 AND (a->>'account_condition_evidence_sha256') ~ '^[0-9a-f]{64}$'
 AND (a->>'operational_policy_id') ~ '^[0-9a-f-]{36}$'
 AND a->'max_jobs' IS NOT DISTINCT FROM '1'::jsonb
 AND jsonb_array_length(a->'job_ids')=1
 AND (a->>'max_pages')::integer BETWEEN 1 AND 10
 AND a->'max_pages' IS NOT DISTINCT FROM a->'settings'->'max_pages'
 AND a->'settings' = jsonb_build_object('provider','llamaparse','adapter_version','llamaparse-v2/1',
    'mode','cost_effective','requested_version','2026-09-28','max_pages',(a->>'max_pages')::integer)
 AND (a->>'per_job_credit_reservation')::numeric >= 3*(a->>'max_pages')::integer
 AND (a->>'credit_ceiling')::numeric = (a->>'per_job_credit_reservation')::numeric
 AND (a->>'usage_value_ceiling_usd')::numeric = (a->>'per_job_usage_value_reservation_usd')::numeric
 AND (a->>'account_observed_at')::timestamptz <= (a->>'approved_at')::timestamptz
 AND a->>'recorded_operator_attestation' IS NOT DISTINCT FROM
 'This exact user-requested job derives from the registered standing free-account policy. The original account observation is retained without claiming a new observation. Shared reservations and prepaid exhaustion control admission; estimates are not an invoice ceiling. No purchase, recharge or automatic resubmission is authorized.') IS TRUE;
$$;
DO $$ DECLARE previous_expression text;
BEGIN
 SELECT pg_get_expr(conbin,conrelid) INTO previous_expression FROM pg_constraint
 WHERE conrelid='product.parse_qualifications'::regclass AND conname='parse_qualification_policy_evidence_v3';
 IF previous_expression IS NULL THEN RAISE EXCEPTION 'Frozen v3 evidence constraint missing'; END IF;
 ALTER TABLE product.parse_qualifications DROP CONSTRAINT parse_qualification_policy_evidence_v3;
 EXECUTE format('ALTER TABLE product.parse_qualifications ADD CONSTRAINT parse_qualification_policy_evidence_v4
 CHECK ((%s) OR ((payload->>''policy'')=''standing-free-account-exact-job/v1''
 AND product.valid_standing_parse_shape(payload)))',previous_expression);
END; $$;

CREATE FUNCTION product.check_standing_parse_authority() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE a jsonb; p jsonb; source record;
BEGIN
 IF TG_TABLE_NAME='parse_qualifications' THEN a:=NEW.payload;
 ELSE SELECT payload INTO a FROM product.parse_qualifications WHERE id=NEW.qualification_id; END IF;
 IF a->>'policy' IS DISTINCT FROM 'standing-free-account-exact-job/v1' THEN RETURN NEW; END IF;
 PERFORM pg_advisory_xact_lock(729041,120);
 SELECT payload INTO p FROM product.operational_provider_policies WHERE id=(a->>'operational_policy_id')::uuid;
 IF p IS NULL OR p->>'provider' IS DISTINCT FROM 'llamaparse'
 OR p->>'credential_sha256' IS DISTINCT FROM a->>'credential_sha256'
 OR p->>'account_reference' IS DISTINCT FROM a->>'account_reference'
 OR (p->>'observed_at')::timestamptz IS DISTINCT FROM (a->>'account_observed_at')::timestamptz
 OR p->>'account_evidence_sha256' IS DISTINCT FROM a->>'account_condition_evidence_sha256'
 OR (a->>'approved_at')::timestamptz<(p->>'approved_at')::timestamptz
 OR (a->>'expires_at')::timestamptz>(p->>'valid_until')::timestamptz
 OR NOT ((a->>'approved_at')::timestamptz<=clock_timestamp() AND (a->>'expires_at')::timestamptz>clock_timestamp())
 OR EXISTS(SELECT 1 FROM product.operational_provider_halts WHERE policy_id=(a->>'operational_policy_id')::uuid)
 THEN RAISE EXCEPTION 'Standing parse policy does not match current registered account' USING ERRCODE='23514'; END IF;
 SELECT j.id,j.owner_key,j.payload,d.state,d.expires_at,d.page_count,f.sha256 INTO source
 FROM product.jobs j JOIN product.documents d ON (d.owner_key,d.id)=(j.owner_key,j.document_id)
 JOIN product.artifacts f ON (f.owner_key,f.id)=(d.owner_key,d.source_artifact_id)
 WHERE j.id=(a->'job_ids'->>0)::uuid;
 IF source.id IS NULL OR source.owner_key IS DISTINCT FROM a->>'owner_key'
 OR source.sha256 IS DISTINCT FROM a->>'source_sha256'
 OR source.page_count NOT BETWEEN 1 AND (a->>'max_pages')::integer
 OR source.state IS DISTINCT FROM 'active' OR source.expires_at<=clock_timestamp()
 OR source.payload->'settings' IS DISTINCT FROM a->'settings'
 OR source.payload->>'status' IS DISTINCT FROM 'queued'
 OR (source.payload->>'created_at')::timestamptz<(p->>'approved_at')::timestamptz
 OR NOT EXISTS(SELECT 1 FROM product.quota_reservations WHERE job_id=source.id)
 THEN RAISE EXCEPTION 'Standing parse must bind exact owned active source and queued job' USING ERRCODE='23514'; END IF;
 IF TG_TABLE_NAME='parse_qualification_reservations' THEN
 IF NOT EXISTS(
 SELECT 1 FROM product.operational_provider_reservations r WHERE r.operation_id=NEW.job_id
 AND r.policy_id=(a->>'operational_policy_id')::uuid AND r.owner_key=a->>'owner_key'
 AND r.source_sha256=a->>'source_sha256' AND r.unit='llama_credits'
 AND r.reserved_amount=NEW.reserved_credits) THEN
 RAISE EXCEPTION 'Standing parse requires its shared account reservation' USING ERRCODE='23514'; END IF;
 END IF;
 RETURN NEW;
END; $$;
CREATE TRIGGER standing_parse_authority_valid BEFORE INSERT ON product.parse_qualifications
 FOR EACH ROW EXECUTE FUNCTION product.check_standing_parse_authority();
CREATE TRIGGER standing_parse_reservation_valid BEFORE INSERT ON product.parse_qualification_reservations
 FOR EACH ROW EXECUTE FUNCTION product.check_standing_parse_authority();

CREATE FUNCTION product.check_standing_extraction_budget() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE e jsonb; p jsonb;
BEGIN
 IF TG_TABLE_NAME='extraction_provider_budgets' THEN e:=NEW.account_evidence;
 ELSE SELECT account_evidence INTO e FROM product.extraction_provider_budgets WHERE authorization_id=NEW.authorization_id; END IF;
 IF e->>'evidence_kind' IS DISTINCT FROM 'standing_account_policy' THEN RETURN NEW; END IF;
 PERFORM pg_advisory_xact_lock(729041,120);
 SELECT payload INTO p FROM product.operational_provider_policies WHERE id=(e->>'operational_policy_id')::uuid;
 IF p IS NULL OR p->>'provider' IS DISTINCT FROM 'sarvam'
 OR p->>'credential_sha256' IS DISTINCT FROM e->>'credential_sha256'
 OR p->>'account_reference' IS DISTINCT FROM e->>'account_reference'
 OR (p->>'observed_at')::timestamptz IS DISTINCT FROM (e->>'observed_at')::timestamptz
 OR (p->>'valid_until')::timestamptz IS DISTINCT FROM (e->>'valid_until')::timestamptz
 OR p->>'account_evidence_sha256' IS DISTINCT FROM e->>'source_observation_sha256'
 OR (p->>'observed_balance')::numeric IS DISTINCT FROM (e->>'observed_balance')::numeric
 OR p->>'observed_balance_unit' IS DISTINCT FROM e->>'observed_balance_unit'
 OR e->'saved_payment_method_present' IS DISTINCT FROM 'false'::jsonb
 OR e->'automatic_recharge_enabled' IS DISTINCT FROM 'false'::jsonb
 OR e->>'funding_observation' IS DISTINCT FROM 'promotional_prepaid_access'
 OR e->>'observed_promotional_balance_inr' IS NOT NULL
 OR (p->>'valid_until')::timestamptz<=clock_timestamp()
 OR EXISTS(SELECT 1 FROM product.operational_provider_halts WHERE policy_id=(e->>'operational_policy_id')::uuid)
 THEN RAISE EXCEPTION 'Standing extraction policy does not match current registered account' USING ERRCODE='23514'; END IF;
 IF TG_TABLE_NAME='extraction_provider_budgets' THEN
 IF EXISTS(
 SELECT 1 FROM product.extractions x WHERE NEW.payload->'run_ids' @> jsonb_build_array(x.id::text)
 AND (x.payload->>'created_at')::timestamptz<(p->>'approved_at')::timestamptz) THEN
 RAISE EXCEPTION 'Standing policy cannot adopt historical extraction work' USING ERRCODE='23514'; END IF;
 END IF;
 IF TG_TABLE_NAME='extraction_provider_reservations' THEN
 IF NOT EXISTS(
 SELECT 1 FROM product.operational_provider_reservations r
 JOIN product.extractions x ON x.id=NEW.run_id
 JOIN product.documents d ON (d.owner_key,d.id)=(x.owner_key,x.document_id)
 JOIN product.artifacts f ON (f.owner_key,f.id)=(d.owner_key,d.source_artifact_id)
 WHERE r.operation_id=NEW.run_id AND r.owner_key=x.owner_key AND r.source_sha256=f.sha256
 AND r.policy_id=(e->>'operational_policy_id')::uuid AND r.unit='inr_estimate'
 AND r.request_sha256=NEW.request_sha256 AND r.reserved_amount=NEW.reserved_estimated_cost_inr) THEN
 RAISE EXCEPTION 'Standing extraction requires shared account reservation' USING ERRCODE='23514'; END IF;
 END IF;
 RETURN NEW;
END; $$;
CREATE TRIGGER standing_extraction_budget_valid BEFORE INSERT ON product.extraction_provider_budgets
 FOR EACH ROW EXECUTE FUNCTION product.check_standing_extraction_budget();
CREATE TRIGGER standing_extraction_reservation_valid BEFORE INSERT ON product.extraction_provider_reservations
 FOR EACH ROW EXECUTE FUNCTION product.check_standing_extraction_budget();
