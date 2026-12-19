-- New opt-in operational authority. Historical finite policies remain unchanged.
-- Separate account units: Sarvam estimates never become an INR prepaid balance.
CREATE TABLE product.operational_provider_policies (
    id uuid PRIMARY KEY,
    provider text NOT NULL CHECK(provider IN ('llamaparse','sarvam')),
    account_reference text NOT NULL,
    credential_sha256 text NOT NULL CHECK(credential_sha256 ~ '^[0-9a-f]{64}$'),
    manifest_sha256 text NOT NULL CHECK(manifest_sha256 ~ '^[0-9a-f]{64}$'),
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(provider,account_reference),
    UNIQUE(provider,credential_sha256),
    CHECK(payload ?& ARRAY['id','provider','account_reference','credential_sha256','policy','no_payment_method_verified',
        'auto_reload_disabled_verified','funding_observation','zero_paid_purchase_intent','provider_invoice_guarantee',
        'observed_at','approved_at','valid_until','observed_balance','observed_balance_unit','initial_credit_balance',
        'pause_on_exhaustion_verified','authorization_reference','authorization_evidence_sha256','account_evidence_sha256','evidence_kind']),
    CHECK(jsonb_typeof(payload->'observed_at') IS NOT DISTINCT FROM 'string'),
    CHECK(jsonb_typeof(payload->'approved_at') IS NOT DISTINCT FROM 'string'),
    CHECK(jsonb_typeof(payload->'valid_until') IS NOT DISTINCT FROM 'string'),
    CHECK(jsonb_typeof(payload->'observed_balance') IS NOT DISTINCT FROM 'string'),
    CHECK(payload->>'id' IS NOT DISTINCT FROM id::text),
    CHECK(payload->>'provider' IS NOT DISTINCT FROM provider),
    CHECK(payload->>'account_reference' IS NOT DISTINCT FROM account_reference),
    CHECK(payload->>'credential_sha256' IS NOT DISTINCT FROM credential_sha256),
    CHECK(payload->>'policy' IS NOT DISTINCT FROM 'operational-free-account/v1'),
    CHECK(payload->>'no_payment_method_verified' IS NOT DISTINCT FROM 'true'),
    CHECK(payload->>'auto_reload_disabled_verified' IS NOT DISTINCT FROM 'true'),
    CHECK(payload->>'funding_observation' IS NOT DISTINCT FROM 'promotional_prepaid_access'),
    CHECK(payload->>'zero_paid_purchase_intent' IS NOT DISTINCT FROM 'true'),
    CHECK(payload->>'provider_invoice_guarantee' IS NOT DISTINCT FROM 'false'),
    CHECK((payload->>'observed_at')::timestamptz <= (payload->>'approved_at')::timestamptz),
    CHECK((payload->>'approved_at')::timestamptz < (payload->>'valid_until')::timestamptz),
    CHECK((payload->>'valid_until')::timestamptz <= '2026-12-19 14:23:22+00'::timestamptz),
    CHECK((payload->>'observed_balance')::numeric > 0),
    CHECK((provider='llamaparse' AND payload->>'observed_balance_unit' IS NOT DISTINCT FROM 'LlamaCloud credits'
        AND payload->>'pause_on_exhaustion_verified' IS NOT DISTINCT FROM 'true'
        AND (payload->>'initial_credit_balance')::numeric IS NOT DISTINCT FROM (payload->>'observed_balance')::numeric)
        OR (provider='sarvam' AND payload->>'observed_balance_unit' IS NOT DISTINCT FROM 'Sarvam API credits'
        AND payload->>'initial_credit_balance' IS NULL AND payload->>'pause_on_exhaustion_verified' IS NULL))
);
CREATE TABLE product.operational_provider_reservations (
    operation_id uuid PRIMARY KEY,
    policy_id uuid NOT NULL REFERENCES product.operational_provider_policies(id),
    owner_key text NOT NULL CHECK(length(owner_key) BETWEEN 1 AND 200),
    request_sha256 text NOT NULL CHECK(request_sha256 ~ '^[0-9a-f]{64}$'),
    source_sha256 text NOT NULL CHECK(source_sha256 ~ '^[0-9a-f]{64}$'),
    settings_sha256 text NOT NULL CHECK(settings_sha256 ~ '^[0-9a-f]{64}$'),
    reserved_amount numeric(24,9) NOT NULL CHECK(reserved_amount>0),
    unit text NOT NULL CHECK(unit IN ('llama_credits','inr_estimate')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX operational_reservation_account ON product.operational_provider_reservations(policy_id);
CREATE TABLE product.operational_provider_outcomes (
    operation_id uuid PRIMARY KEY REFERENCES product.operational_provider_reservations(operation_id),
    status text NOT NULL CHECK(status IN ('succeeded','rejected','failed','unknown')),
    actual_amount numeric(24,9) CHECK(actual_amount>=0),
    reason text,
    halt_reason text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK(status<>'unknown' OR actual_amount IS NULL)
);
CREATE TABLE product.operational_provider_halts (
    policy_id uuid PRIMARY KEY REFERENCES product.operational_provider_policies(id),
    reason text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TRIGGER operational_policy_immutable BEFORE UPDATE OR DELETE ON product.operational_provider_policies
    FOR EACH ROW EXECUTE FUNCTION product.protect_test_allowance();
CREATE TRIGGER operational_reservation_immutable BEFORE UPDATE OR DELETE ON product.operational_provider_reservations
    FOR EACH ROW EXECUTE FUNCTION product.protect_test_allowance();
CREATE TRIGGER operational_outcome_immutable BEFORE UPDATE OR DELETE ON product.operational_provider_outcomes
    FOR EACH ROW EXECUTE FUNCTION product.protect_test_allowance();
CREATE TRIGGER operational_halt_immutable BEFORE UPDATE OR DELETE ON product.operational_provider_halts
    FOR EACH ROW EXECUTE FUNCTION product.protect_test_allowance();

CREATE FUNCTION product.check_operational_reservation() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE p product.operational_provider_policies%ROWTYPE; committed numeric;
BEGIN
    PERFORM pg_advisory_xact_lock(729041,120);
    SELECT * INTO p FROM product.operational_provider_policies WHERE id=NEW.policy_id;
    IF p.id IS NULL OR (p.payload->>'approved_at')::timestamptz>clock_timestamp()
       OR (p.payload->>'valid_until')::timestamptz<=clock_timestamp()
       OR EXISTS(SELECT 1 FROM product.operational_provider_halts WHERE policy_id=p.id)
       OR NEW.unit IS DISTINCT FROM (CASE p.provider WHEN 'llamaparse' THEN 'llama_credits' ELSE 'inr_estimate' END) THEN
        RAISE EXCEPTION 'operational provider policy is unavailable' USING ERRCODE='23514';
    END IF;
    SELECT coalesce(sum(CASE WHEN o.actual_amount IS NULL THEN r.reserved_amount ELSE o.actual_amount END),0)
      INTO committed FROM product.operational_provider_reservations r LEFT JOIN product.operational_provider_outcomes o
      ON o.operation_id=r.operation_id WHERE r.policy_id=p.id;
    IF p.provider='llamaparse' AND committed+NEW.reserved_amount>(p.payload->>'initial_credit_balance')::numeric THEN
        RAISE EXCEPTION 'operational free credits are exhausted' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER operational_reservation_valid BEFORE INSERT ON product.operational_provider_reservations
    FOR EACH ROW EXECUTE FUNCTION product.check_operational_reservation();

CREATE FUNCTION product.check_operational_outcome() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE r product.operational_provider_reservations%ROWTYPE; expected_halt text;
BEGIN
    PERFORM pg_advisory_xact_lock(729041,120);
    SELECT * INTO r FROM product.operational_provider_reservations WHERE operation_id=NEW.operation_id;
    expected_halt := CASE WHEN NEW.status='unknown' THEN 'provider_dispatch_unknown'
        WHEN NEW.actual_amount IS NULL THEN 'provider_usage_unknown'
        WHEN NEW.actual_amount>r.reserved_amount THEN 'provider_usage_exceeded_reservation'
        WHEN NEW.reason IN ('provider_credits_exhausted','provider_billing_required','provider_quota_exhausted',
            'provider_unauthorized','provider_account_changed','provider_usage_unknown','provider_dispatch_unknown',
            'provider_usage_exceeded_reservation','provider_unavailable') THEN NEW.reason ELSE NULL END;
    IF NEW.halt_reason IS DISTINCT FROM expected_halt THEN
        RAISE EXCEPTION 'operational outcome halt classification does not match usage' USING ERRCODE='23514';
    END IF;
    IF expected_halt IS NOT NULL THEN
        INSERT INTO product.operational_provider_halts(policy_id,reason) VALUES(r.policy_id,expected_halt) ON CONFLICT DO NOTHING;
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER operational_outcome_valid BEFORE INSERT ON product.operational_provider_outcomes
    FOR EACH ROW EXECUTE FUNCTION product.check_operational_outcome();
