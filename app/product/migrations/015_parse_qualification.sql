-- Operator-attested qualification is distinct from simulation and customer credits.
-- These local caps are NOT proof of provider liability; external evidence is required.
CREATE TABLE product.parse_qualifications (
    id uuid PRIMARY KEY,
    manifest_sha256 text NOT NULL CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$'),
    authorization_reference text NOT NULL UNIQUE,
    authorization_evidence_sha256 text NOT NULL UNIQUE CHECK (authorization_evidence_sha256 ~ '^[0-9a-f]{64}$'),
    payload jsonb NOT NULL,
    CHECK (jsonb_typeof(payload)='object'),
    CHECK (payload ?& ARRAY['owner_key','account_reference','credential_sha256','settings','job_ids','max_jobs','max_pages',
        'credit_ceiling','usage_value_ceiling_usd','paid_charge_ceiling_usd','per_job_credit_reservation',
        'per_job_usage_value_reservation_usd','per_job_paid_charge_reservation_usd','price_version','usage_value_basis',
        'approved_at','expires_at','authorization_reference','authorization_evidence_sha256',
        'billing_assurance_reference','billing_assurance_evidence_sha256','operator_reference','recorded_operator_attestation']),
    CHECK (jsonb_typeof(payload->'owner_key') IS NOT DISTINCT FROM 'string'),
    CHECK ((payload->>'credential_sha256') ~ '^[0-9a-f]{64}$'),
    CHECK (jsonb_typeof(payload->'settings') IS NOT DISTINCT FROM 'object'),
    CHECK ((payload->>'expires_at')::timestamptz > (payload->>'approved_at')::timestamptz
        AND (payload->>'expires_at')::timestamptz <= (payload->>'approved_at')::timestamptz + interval '7 days'),
    CHECK (payload->>'id' IS NOT DISTINCT FROM id::text),
    CHECK (payload->>'provider' IS NOT DISTINCT FROM 'llamaparse'),
    CHECK (payload->>'policy' IS NOT DISTINCT FROM 'hard-cumulative-100-credits-zero-paid/v1'),
    CHECK (payload->>'authorization_reference' IS NOT DISTINCT FROM authorization_reference),
    CHECK (payload->>'authorization_evidence_sha256' IS NOT DISTINCT FROM authorization_evidence_sha256),
    CHECK ((payload->>'credit_ceiling')::numeric > 0 AND (payload->>'credit_ceiling')::numeric <= 100),
    CHECK ((payload->>'usage_value_ceiling_usd')::numeric>0 AND (payload->>'usage_value_ceiling_usd')::numeric<=0.15),
    CHECK ((payload->>'per_job_usage_value_reservation_usd')::numeric >= (payload->>'per_job_credit_reservation')::numeric * 0.0015
        AND (payload->>'per_job_usage_value_reservation_usd')::numeric <= (payload->>'usage_value_ceiling_usd')::numeric),
    CHECK (payload->>'price_version' IS NOT DISTINCT FROM 'llamaparse-public-base-credits-2026-11-11'),
    CHECK (payload->>'usage_value_basis' IS NOT DISTINCT FROM 'historical-qualification-100-credits-equals-0.15-usd'),
    CHECK ((payload->>'paid_charge_ceiling_usd')::numeric IS NOT DISTINCT FROM 0::numeric),
    CHECK ((payload->>'per_job_paid_charge_reservation_usd')::numeric IS NOT DISTINCT FROM 0::numeric),
    CHECK ((payload->>'per_job_credit_reservation')::numeric > 0
        AND (payload->>'per_job_credit_reservation')::numeric <= (payload->>'credit_ceiling')::numeric),
    CHECK ((payload->>'max_jobs')::integer BETWEEN 1 AND 100),
    CHECK ((payload->>'max_pages')::integer BETWEEN 1 AND 1000),
    CHECK (jsonb_typeof(payload->'job_ids') IS NOT DISTINCT FROM 'array'),
    CHECK (jsonb_array_length(payload->'job_ids') BETWEEN 1 AND 100)
);
CREATE TABLE product.parse_qualification_reservations (
    job_id uuid PRIMARY KEY REFERENCES product.worker_executions(job_id) DEFERRABLE INITIALLY DEFERRED,
    qualification_id uuid NOT NULL REFERENCES product.parse_qualifications(id),
    reserved_pages integer NOT NULL CHECK (reserved_pages BETWEEN 1 AND 10),
    reserved_credits numeric NOT NULL CHECK (reserved_credits > 0 AND reserved_credits <= 100),
    reserved_value_usd numeric NOT NULL CHECK (reserved_value_usd>0 AND reserved_value_usd<=0.15),
    reserved_paid_usd numeric NOT NULL CHECK (reserved_paid_usd=0),
    reserved_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX parse_qualification_totals ON product.parse_qualification_reservations(qualification_id);
CREATE TRIGGER parse_qualifications_immutable BEFORE UPDATE OR DELETE ON product.parse_qualifications
    FOR EACH ROW EXECUTE FUNCTION product.protect_test_allowance();
CREATE TRIGGER parse_qualification_reservations_immutable BEFORE UPDATE OR DELETE ON product.parse_qualification_reservations
    FOR EACH ROW EXECUTE FUNCTION product.protect_test_allowance();

CREATE FUNCTION product.check_parse_qualification() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE a jsonb; j product.jobs%ROWTYPE; total record;
BEGIN
    PERFORM pg_advisory_xact_lock(729041,103);
    SELECT payload INTO a FROM product.parse_qualifications WHERE id=NEW.qualification_id;
    SELECT * INTO j FROM product.jobs WHERE id=NEW.job_id;
    IF a IS NULL OR j.id IS NULL OR (a->>'expires_at')::timestamptz<=clock_timestamp()
       OR j.owner_key IS DISTINCT FROM a->>'owner_key'
       OR NOT (a->'job_ids' @> jsonb_build_array(NEW.job_id::text))
       OR j.payload->'settings' IS DISTINCT FROM a->'settings'
       OR j.payload->>'status' IS DISTINCT FROM 'queued'
       OR NOT EXISTS (SELECT 1 FROM product.quota_reservations q WHERE q.job_id=j.id)
       OR EXISTS (SELECT 1 FROM product.test_allowance_reservations t WHERE t.job_id=j.id)
       OR NEW.reserved_pages IS DISTINCT FROM (j.payload->'settings'->>'max_pages')::integer
       OR NEW.reserved_credits IS DISTINCT FROM (a->>'per_job_credit_reservation')::numeric
       OR NEW.reserved_credits < NEW.reserved_pages * (CASE j.payload->'settings'->>'mode'
           WHEN 'fast' THEN 1 WHEN 'cost_effective' THEN 3 WHEN 'agentic' THEN 10 ELSE 1000 END)
       OR NEW.reserved_value_usd IS DISTINCT FROM (a->>'per_job_usage_value_reservation_usd')::numeric
       OR NEW.reserved_paid_usd IS DISTINCT FROM (a->>'per_job_paid_charge_reservation_usd')::numeric THEN
        RAISE EXCEPTION 'qualification does not match approved scope' USING ERRCODE='23514';
    END IF;
    SELECT count(*) AS jobs,coalesce(sum(reserved_pages),0) AS pages,
        coalesce(sum(reserved_credits),0) AS credits,coalesce(sum(reserved_value_usd),0) AS value,coalesce(sum(reserved_paid_usd),0) AS paid
        INTO total FROM product.parse_qualification_reservations WHERE qualification_id=NEW.qualification_id;
    IF total.jobs+1>(a->>'max_jobs')::integer OR total.pages+NEW.reserved_pages>(a->>'max_pages')::integer
       OR total.credits+NEW.reserved_credits>(a->>'credit_ceiling')::numeric
       OR total.value+NEW.reserved_value_usd>(a->>'usage_value_ceiling_usd')::numeric
       OR total.paid+NEW.reserved_paid_usd>(a->>'paid_charge_ceiling_usd')::numeric
       OR EXISTS (SELECT 1 FROM product.parse_qualification_reservations r JOIN product.jobs previous ON previous.id=r.job_id
           WHERE r.qualification_id=NEW.qualification_id AND (previous.payload->'usage'->>'actual_credits')::numeric>r.reserved_credits) THEN
        RAISE EXCEPTION 'finite qualification exhausted' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER parse_qualification_valid BEFORE INSERT ON product.parse_qualification_reservations
    FOR EACH ROW EXECUTE FUNCTION product.check_parse_qualification();
