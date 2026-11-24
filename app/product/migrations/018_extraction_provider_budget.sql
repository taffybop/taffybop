-- Provider estimates are separate from customer credits and observed invoices.
-- Immutable reservations are never refunded or replenished by this ledger.
CREATE TABLE product.extraction_provider_budgets (
    authorization_id uuid PRIMARY KEY REFERENCES product.extraction_transport_authorizations(id),
    manifest_sha256 text NOT NULL CHECK(manifest_sha256 ~ '^[0-9a-f]{64}$'),
    payload jsonb NOT NULL,
    account_evidence jsonb NOT NULL,
    CHECK(payload->>'authorization_id' IS NOT DISTINCT FROM authorization_id::text),
    CHECK(payload->>'zero_paid_purchase_intent' IS NOT DISTINCT FROM 'true'),
    CHECK(payload->>'limits_kind' IS NOT DISTINCT FROM 'local-inr-estimate-not-provider-invoice-bound')
);
CREATE TABLE product.extraction_provider_reservations (
    run_id uuid PRIMARY KEY REFERENCES product.extraction_allowance_reservations(run_id),
    authorization_id uuid NOT NULL REFERENCES product.extraction_provider_budgets(authorization_id),
    claim_token uuid NOT NULL,
    request_sha256 text NOT NULL CHECK(request_sha256 ~ '^[0-9a-f]{64}$'),
    input_token_limit integer NOT NULL CHECK(input_token_limit>0),
    output_token_limit integer NOT NULL CHECK(output_token_limit>0),
    reserved_estimated_cost_inr numeric(20,9) NOT NULL CHECK(reserved_estimated_cost_inr>0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE product.extraction_provider_outcomes (
    run_id uuid PRIMARY KEY REFERENCES product.extraction_provider_reservations(run_id),
    result_status text NOT NULL CHECK(result_status IN ('succeeded','needs_review','failed','submission_unknown')),
    input_tokens integer CHECK(input_tokens>=0),
    output_tokens integer CHECK(output_tokens>=0),
    actual_estimated_cost_inr numeric(20,9) CHECK(actual_estimated_cost_inr>=0),
    billed_cost_inr numeric(20,9) CHECK(billed_cost_inr IS NULL),
    halt_reason text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TRIGGER extraction_provider_budget_immutable BEFORE UPDATE OR DELETE ON product.extraction_provider_budgets
    FOR EACH ROW EXECUTE FUNCTION product.protect_extraction_allowance();
CREATE TRIGGER extraction_provider_reservation_immutable BEFORE UPDATE OR DELETE ON product.extraction_provider_reservations
    FOR EACH ROW EXECUTE FUNCTION product.protect_extraction_allowance();
CREATE TRIGGER extraction_provider_outcome_immutable BEFORE UPDATE OR DELETE ON product.extraction_provider_outcomes
    FOR EACH ROW EXECUTE FUNCTION product.protect_extraction_allowance();

CREATE FUNCTION product.check_extraction_provider_reservation() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE b product.extraction_provider_budgets%ROWTYPE; a product.extraction_transport_authorizations%ROWTYPE;
    e product.extractions%ROWTYPE; used_calls integer; used_inr numeric;
BEGIN
    PERFORM pg_advisory_xact_lock(729041,103);
    PERFORM pg_advisory_xact_lock(729041,107);
    SELECT * INTO b FROM product.extraction_provider_budgets WHERE authorization_id=NEW.authorization_id FOR UPDATE;
    SELECT * INTO a FROM product.extraction_transport_authorizations WHERE id=NEW.authorization_id;
    SELECT * INTO e FROM product.extractions WHERE id=NEW.run_id;
    SELECT count(*),coalesce(sum(reserved_estimated_cost_inr),0) INTO used_calls,used_inr
        FROM product.extraction_provider_reservations WHERE authorization_id=NEW.authorization_id;
    IF b.authorization_id IS NULL OR a.id IS NULL OR e.id IS NULL
        OR a.payload->'settings'->>'provider' IS DISTINCT FROM 'sarvam'
        OR e.payload->>'status' IS DISTINCT FROM 'extracting' OR e.claim_token IS DISTINCT FROM NEW.claim_token
        OR e.lease_until<=clock_timestamp() OR e.owner_key IS DISTINCT FROM a.owner_key
        OR e.payload->'settings' IS DISTINCT FROM b.payload->'settings'
        OR b.payload->'settings' IS DISTINCT FROM a.payload->'settings'
        OR NOT(b.payload->'run_ids' @> jsonb_build_array(e.id::text))
        OR NEW.input_token_limit IS DISTINCT FROM (b.payload->>'max_input_tokens_per_call')::integer
        OR NEW.output_token_limit IS DISTINCT FROM (b.payload->>'max_output_tokens_per_call')::integer
        OR NEW.reserved_estimated_cost_inr IS DISTINCT FROM
            ((CASE b.payload->'settings'->>'model' WHEN 'gemma4' THEN 35 WHEN 'sarvam-105b' THEN 10 END)*NEW.input_token_limit
            +(CASE b.payload->'settings'->>'model' WHEN 'gemma4' THEN 90 WHEN 'sarvam-105b' THEN 25 END)*NEW.output_token_limit)::numeric/1000000
        OR (b.payload->>'expires_at')::timestamptz<=clock_timestamp()
        OR (b.account_evidence->>'valid_until')::timestamptz<=clock_timestamp()
        OR (b.account_evidence->>'observed_at')::timestamptz>clock_timestamp()
        OR used_calls+1>(b.payload->>'max_calls')::integer
        OR used_inr+NEW.reserved_estimated_cost_inr>(b.payload->>'total_estimated_cost_inr')::numeric
        OR EXISTS(SELECT 1 FROM product.extraction_provider_reservations r
            LEFT JOIN product.extraction_provider_outcomes o ON o.run_id=r.run_id
            WHERE r.authorization_id=NEW.authorization_id AND (o.run_id IS NULL OR o.halt_reason IS NOT NULL)) THEN
        RAISE EXCEPTION 'provider reservation is outside finite estimate policy' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER extraction_provider_reservation_valid BEFORE INSERT ON product.extraction_provider_reservations
    FOR EACH ROW EXECUTE FUNCTION product.check_extraction_provider_reservation();

CREATE FUNCTION product.check_extraction_provider_dispatch() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS(SELECT 1 FROM product.extraction_transport_authorizations a WHERE a.id=NEW.authorization_id
        AND a.payload->'settings'->>'provider'='sarvam')
        AND NOT EXISTS(SELECT 1 FROM product.extraction_provider_reservations r
            WHERE r.run_id=NEW.run_id AND r.authorization_id=NEW.authorization_id
            AND r.claim_token=NEW.claim_token AND r.request_sha256=NEW.request_sha256) THEN
        RAISE EXCEPTION 'Sarvam dispatch requires its provider estimate reservation' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER extraction_provider_dispatch_valid BEFORE INSERT ON product.extraction_transport_dispatches
    FOR EACH ROW EXECUTE FUNCTION product.check_extraction_provider_dispatch();
