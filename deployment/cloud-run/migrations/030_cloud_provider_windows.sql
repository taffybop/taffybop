-- A deploy installs no authority. Only an operator may append an explicitly
-- approved, funded window to an expired account after draining existing work.
-- Historical credentials, observations, reservations and reconciliations stay put.
CREATE TABLE product.cloud_provider_windows (
    id uuid PRIMARY KEY,
    policy_id uuid NOT NULL REFERENCES product.operational_provider_policies(id),
    config_sha256 text NOT NULL CHECK (config_sha256 ~ '^[0-9a-f]{64}$'),
    policy_sha256 text NOT NULL CHECK (policy_sha256 ~ '^[0-9a-f]{64}$'),
    approval_sha256 text NOT NULL UNIQUE CHECK (approval_sha256 ~ '^[0-9a-f]{64}$'),
    observation_sha256 text NOT NULL UNIQUE CHECK (observation_sha256 ~ '^[0-9a-f]{64}$'),
    retained_evidence_sha256 text NOT NULL CHECK (retained_evidence_sha256 ~ '^[0-9a-f]{64}$'),
    owner_decision_sha256 text NOT NULL CHECK (owner_decision_sha256 ~ '^[0-9a-f]{64}$'),
    observed_at timestamptz NOT NULL,
    approved_at timestamptz NOT NULL,
    starts_at timestamptz NOT NULL,
    valid_until timestamptz NOT NULL,
    observed_balance numeric(24,9) NOT NULL CHECK (observed_balance > 0 AND observed_balance <= 1e12),
    additional_limit numeric(24,9) NOT NULL CHECK (additional_limit > 0 AND additional_limit <= 1e12),
    committed_at_start numeric(24,9) NOT NULL CHECK (committed_at_start >= 0 AND committed_at_start <= 1e12),
    unit text NOT NULL CHECK (unit IN ('llama_credits','inr_estimate')),
    no_payment_method boolean NOT NULL CHECK (no_payment_method),
    auto_reload_disabled boolean NOT NULL CHECK (auto_reload_disabled),
    pause_on_exhaustion boolean,
    UNIQUE(policy_id,starts_at),
    UNIQUE(policy_id,retained_evidence_sha256),
    UNIQUE(policy_id,owner_decision_sha256),
    CHECK (isfinite(observed_at) AND isfinite(approved_at) AND isfinite(starts_at) AND isfinite(valid_until)
        AND observed_at <= approved_at AND approved_at <= starts_at AND starts_at < valid_until
        AND starts_at - observed_at <= interval '24 hours'
        AND valid_until - approved_at <= interval '720 hours'),
    CHECK ((unit='llama_credits' AND pause_on_exhaustion IS TRUE AND additional_limit<=observed_balance)
        OR (unit='inr_estimate' AND pause_on_exhaustion IS NULL
            AND valid_until<='2027-01-01 00:00:00+00'::timestamptz))
);

CREATE FUNCTION product.validate_cloud_provider_window() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE p product.operational_provider_policies%ROWTYPE; committed numeric; pending boolean;
BEGIN
    PERFORM pg_advisory_xact_lock(729041,120);
    SELECT * INTO STRICT p FROM product.operational_provider_policies WHERE id=NEW.policy_id;
    NEW.starts_at := clock_timestamp();
    SELECT coalesce(sum(coalesce(o.actual_amount,r.reserved_amount)),0),
           coalesce(bool_or(o.operation_id IS NULL),false) INTO committed,pending
      FROM product.operational_provider_reservations r
      LEFT JOIN product.operational_provider_outcomes o USING(operation_id)
      WHERE r.policy_id=p.id;
    IF pending OR committed IS DISTINCT FROM NEW.committed_at_start
       OR p.manifest_sha256 IS DISTINCT FROM NEW.policy_sha256
       OR NEW.unit IS DISTINCT FROM (CASE p.provider WHEN 'llamaparse' THEN 'llama_credits' ELSE 'inr_estimate' END)
       OR (p.provider='llamaparse' AND committed+NEW.additional_limit>(p.payload->>'initial_credit_balance')::numeric)
       OR NEW.observed_at <= (p.payload->>'observed_at')::timestamptz
       OR NEW.starts_at < (p.payload->>'valid_until')::timestamptz
       OR NEW.owner_decision_sha256=p.payload->>'authorization_evidence_sha256'
       OR NEW.retained_evidence_sha256=p.payload->>'account_evidence_sha256'
       OR product.operational_effective_halt(p.id) IS NOT NULL
       OR NOT EXISTS(SELECT 1 FROM product.cloud_run_deployment WHERE singleton AND active
                      AND config_sha256=NEW.config_sha256)
       OR EXISTS(SELECT 1 FROM product.cloud_provider_windows w WHERE w.policy_id=p.id
                  AND (w.valid_until>NEW.starts_at OR w.observed_at>=NEW.observed_at))
       OR EXISTS(SELECT 1 FROM product.worker_executions WHERE capacity_slot IS NOT NULL)
       OR EXISTS(SELECT 1 FROM product.jobs WHERE payload->>'status' NOT IN ('succeeded','failed','cancelled'))
       OR EXISTS(SELECT 1 FROM product.extractions WHERE payload->>'status' NOT IN ('succeeded','needs_review','failed')
                 AND NOT product.extraction_disconnect_resolved(id))
       OR EXISTS(SELECT 1 FROM product.document_processes WHERE payload->>'status' NOT IN ('succeeded','needs_review','failed')
                 AND NOT product.extraction_disconnect_resolved((payload->>'extraction_id')::uuid))
    THEN RAISE EXCEPTION 'Cloud provider window cannot be activated' USING ERRCODE='23514'; END IF;
    RETURN NEW;
END; $$;
CREATE TRIGGER cloud_provider_window_valid BEFORE INSERT ON product.cloud_provider_windows
    FOR EACH ROW EXECUTE FUNCTION product.validate_cloud_provider_window();
CREATE TRIGGER cloud_provider_window_immutable BEFORE UPDATE OR DELETE ON product.cloud_provider_windows
    FOR EACH ROW EXECUTE FUNCTION product.protect_test_allowance();

-- The original evidence remains the root of trust. The supplemental proof is
-- attached to the window. A new time range never changes the account balance.
CREATE FUNCTION product.cloud_policy_payload(p_id uuid) RETURNS jsonb LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN w.id IS NULL AND p.payload->>'evidence_kind'='synthetic_mock' THEN p.payload
      WHEN w.id IS NULL THEN NULL ELSE
      p.payload || jsonb_build_object('approved_at',w.starts_at,'valid_until',w.valid_until) END
    FROM product.operational_provider_policies p
    LEFT JOIN LATERAL (
      SELECT w.id,w.starts_at,w.valid_until FROM product.cloud_provider_windows w
      JOIN product.cloud_run_deployment d ON d.singleton AND d.active AND d.config_sha256=w.config_sha256
      WHERE w.policy_id=p.id AND w.policy_sha256=p.manifest_sha256
      ORDER BY w.starts_at DESC LIMIT 1
    ) w ON true WHERE p.id=p_id
$$;

-- Keep the exact previous guards, including the effective halt check from 026.
-- Replace only the policy lookup and fail the migration on unexpected definitions.
DO $$ DECLARE f text; definition text; original text; replacement text; field_name text;
BEGIN
 FOREACH f IN ARRAY ARRAY['check_operational_reservation','check_standing_parse_authority','check_standing_extraction_budget'] LOOP
  SELECT pg_get_functiondef(('product.'||f||'()')::regprocedure) INTO definition;
  IF f='check_operational_reservation' THEN
    original := 'SELECT * INTO p FROM product.operational_provider_policies WHERE id=NEW.policy_id;';
    replacement := original || ' p.payload:=product.cloud_policy_payload(NEW.policy_id);';
  ELSE
    field_name := CASE f WHEN 'check_standing_parse_authority' THEN 'a' ELSE 'e' END;
    original := format('SELECT payload INTO p FROM product.operational_provider_policies WHERE id=(%s->>''operational_policy_id'')::uuid;',field_name);
    replacement := format('SELECT product.cloud_policy_payload((%s->>''operational_policy_id'')::uuid) INTO p;',field_name);
  END IF;
  IF strpos(definition,'product.operational_effective_halt(')=0
     OR cardinality(string_to_array(definition,original))<>2 THEN
    RAISE EXCEPTION 'Unexpected frozen policy check in %',f;
  END IF;
  EXECUTE replace(definition,original,replacement);
 END LOOP;
END; $$;

CREATE FUNCTION product.check_cloud_reservation_limit() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE w product.cloud_provider_windows%ROWTYPE; committed numeric;
BEGIN
    PERFORM pg_advisory_xact_lock(729041,120);
    SELECT * INTO w FROM product.cloud_provider_windows
      WHERE policy_id=NEW.policy_id ORDER BY starts_at DESC LIMIT 1;
    IF NOT FOUND THEN
        IF EXISTS (SELECT 1 FROM product.operational_provider_policies WHERE id=NEW.policy_id
                    AND payload->>'evidence_kind'='synthetic_mock') THEN RETURN NEW; END IF;
        RAISE EXCEPTION 'Hosted provider window missing' USING ERRCODE='23514';
    END IF;
    SELECT coalesce(sum(coalesce(o.actual_amount,r.reserved_amount)),0) INTO committed
      FROM product.operational_provider_reservations r
      LEFT JOIN product.operational_provider_outcomes o USING(operation_id)
      WHERE r.policy_id=NEW.policy_id;
    IF NOT EXISTS (SELECT 1 FROM product.cloud_run_deployment WHERE singleton AND active
                   AND config_sha256=w.config_sha256)
       OR w.unit IS DISTINCT FROM NEW.unit OR clock_timestamp()<w.starts_at OR clock_timestamp()>=w.valid_until
       OR committed < w.committed_at_start
       OR committed+NEW.reserved_amount > w.committed_at_start+w.additional_limit
    THEN RAISE EXCEPTION 'Cloud provider allocation exhausted or inactive' USING ERRCODE='23514'; END IF;
    RETURN NEW;
END; $$;
CREATE TRIGGER cloud_provider_reservation_limit BEFORE INSERT ON product.operational_provider_reservations
    FOR EACH ROW EXECUTE FUNCTION product.check_cloud_reservation_limit();

