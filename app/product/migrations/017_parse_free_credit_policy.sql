-- Explicit alternate smoke policy. This permits recording reviewed evidence;
-- it neither creates an approval nor changes any existing immutable manifest.
DO $$
DECLARE constraint_name text; matches integer := 0;
BEGIN
    FOR constraint_name IN SELECT conname FROM pg_constraint
        WHERE conrelid='product.parse_qualifications'::regclass AND contype='c'
          AND pg_get_constraintdef(oid) LIKE '%hard-cumulative-100-credits-zero-paid/v1%'
    LOOP
        EXECUTE format('ALTER TABLE product.parse_qualifications DROP CONSTRAINT %I', constraint_name);
        matches := matches + 1;
    END LOOP;
    IF matches <> 1 THEN
        RAISE EXCEPTION 'Expected the frozen qualification policy constraint';
    END IF;
END;
$$;

ALTER TABLE product.parse_qualifications ADD CONSTRAINT parse_qualification_policy_v2
    CHECK (((payload->>'policy') IN ('hard-cumulative-100-credits-zero-paid/v1',
        'app-reserved-free-credits-zero-paid/v1')) IS TRUE);

-- Migration 015 required billing-assurance fields for every record. Preserve
-- them for the hard policy, but do not mislabel observed account evidence as a
-- provider billing guarantee under the explicitly accepted alternative.
DO $$
DECLARE constraint_name text; matches integer := 0;
BEGIN
    FOR constraint_name IN SELECT conname FROM pg_constraint
        WHERE conrelid='product.parse_qualifications'::regclass AND contype='c'
          AND pg_get_constraintdef(oid) LIKE '%billing_assurance_reference%'
          AND pg_get_constraintdef(oid) LIKE '%?&%'
    LOOP
        EXECUTE format('ALTER TABLE product.parse_qualifications DROP CONSTRAINT %I', constraint_name);
        matches := matches + 1;
    END LOOP;
    IF matches <> 1 THEN
        RAISE EXCEPTION 'Expected the frozen qualification evidence-field constraint';
    END IF;
END;
$$;

ALTER TABLE product.parse_qualifications ADD CONSTRAINT parse_qualification_required_fields_v2
    CHECK (payload ?& ARRAY['owner_key','account_reference','credential_sha256','settings','job_ids','max_jobs','max_pages',
        'credit_ceiling','usage_value_ceiling_usd','paid_charge_ceiling_usd','per_job_credit_reservation',
        'per_job_usage_value_reservation_usd','per_job_paid_charge_reservation_usd','price_version','usage_value_basis',
        'approved_at','expires_at','authorization_reference','authorization_evidence_sha256',
        'operator_reference','recorded_operator_attestation']);

ALTER TABLE product.parse_qualifications ADD CONSTRAINT parse_qualification_policy_evidence_v2 CHECK (
    CASE payload->>'policy'
    WHEN 'hard-cumulative-100-credits-zero-paid/v1' THEN
        (payload ?& ARRAY['billing_assurance_reference','billing_assurance_evidence_sha256']
         AND jsonb_typeof(payload->'billing_assurance_reference') IS NOT DISTINCT FROM 'string'
         AND ((payload->>'billing_assurance_evidence_sha256') ~ '^[0-9a-f]{64}$') IS TRUE
         AND payload->>'recorded_operator_attestation' IS NOT DISTINCT FROM
             'I independently verified explicit user authorization and provider-enforced cumulative credit and zero-paid-charge ceilings covering concurrent, in-flight, delayed and retained-storage charges for this exact account and scope. Application estimates and local reservations are not proof of these billing assurances.'
         AND NOT (payload ?| ARRAY['account_observed_at','initial_free_credit_balance','free_or_prepaid_account_verified',
             'no_payment_method_verified','auto_reload_disabled_verified','pause_on_exhaustion_verified',
             'user_accepted_estimate_overshoot','account_condition_reference','account_condition_evidence_sha256']))
    WHEN 'app-reserved-free-credits-zero-paid/v1' THEN
        (payload ?& ARRAY['account_observed_at','initial_free_credit_balance','free_or_prepaid_account_verified',
            'no_payment_method_verified','auto_reload_disabled_verified','pause_on_exhaustion_verified',
            'user_accepted_estimate_overshoot','account_condition_reference','account_condition_evidence_sha256']
         AND NOT (payload ?| ARRAY['billing_assurance_reference','billing_assurance_evidence_sha256'])
         AND payload->'free_or_prepaid_account_verified' IS NOT DISTINCT FROM 'true'::jsonb
         AND payload->'no_payment_method_verified' IS NOT DISTINCT FROM 'true'::jsonb
         AND payload->'auto_reload_disabled_verified' IS NOT DISTINCT FROM 'true'::jsonb
         AND payload->'pause_on_exhaustion_verified' IS NOT DISTINCT FROM 'true'::jsonb
         AND payload->'user_accepted_estimate_overshoot' IS NOT DISTINCT FROM 'true'::jsonb
         AND jsonb_typeof(payload->'account_observed_at') IS NOT DISTINCT FROM 'string'
         AND ((payload->>'account_observed_at')::timestamptz <= (payload->>'approved_at')::timestamptz
              AND (payload->>'account_observed_at')::timestamptz >= (payload->>'approved_at')::timestamptz - interval '60 minutes') IS TRUE
         AND ((payload->>'initial_free_credit_balance')::numeric >= (payload->>'credit_ceiling')::numeric
              AND (payload->>'initial_free_credit_balance')::numeric <= 1000000000000) IS TRUE
         AND jsonb_typeof(payload->'account_condition_reference') IS NOT DISTINCT FROM 'string'
         AND (length(payload->>'account_condition_reference') BETWEEN 8 AND 200) IS TRUE
         AND ((payload->>'account_condition_evidence_sha256') ~ '^[0-9a-f]{64}$') IS TRUE
         AND ((payload->>'max_jobs')::integer BETWEEN 1 AND 2
              AND (payload->>'max_pages')::integer = (payload->>'max_jobs')::integer
              AND jsonb_array_length(payload->'job_ids') = (payload->>'max_jobs')::integer) IS TRUE
         AND payload->'settings' = '{"provider":"llamaparse","adapter_version":"llamaparse-v2/1","mode":"cost_effective","requested_version":"2026-09-28","max_pages":1}'::jsonb
         AND ((payload->>'per_job_credit_reservation')::numeric * (payload->>'max_jobs')::integer <= (payload->>'credit_ceiling')::numeric
              AND (payload->>'per_job_usage_value_reservation_usd')::numeric * (payload->>'max_jobs')::integer <= (payload->>'usage_value_ceiling_usd')::numeric) IS TRUE
         AND payload->>'recorded_operator_attestation' IS NOT DISTINCT FROM
             'I independently verified explicit user authorization accepting this finite application-reservation policy and estimated-credit overshoot for the exact account, credential, jobs and settings. I verified a recent free/prepaid credit balance covering the application reservation budget, no payment method, auto-reload disabled and pause-on-exhaustion enabled. The user accepts that these reservations are not a provider-enforced final-credit ceiling and final credits may exceed them. Paid-charge authorization remains zero; no paid upgrade, top-up, additional job or automatic resubmission is authorized.')
    ELSE false END
);

CREATE FUNCTION product.check_parse_free_credit_evidence() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE a jsonb;
BEGIN
    IF TG_TABLE_NAME='parse_qualifications' THEN
        a := NEW.payload;
    ELSE
        SELECT payload INTO a FROM product.parse_qualifications WHERE id=NEW.qualification_id;
    END IF;
    IF a->>'policy'='app-reserved-free-credits-zero-paid/v1'
       AND NOT (((a->>'account_observed_at')::timestamptz BETWEEN clock_timestamp()-interval '60 minutes' AND clock_timestamp()) IS TRUE) THEN
        RAISE EXCEPTION 'Recent free-credit account evidence is required for new registration and submission' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER parse_free_credit_registration_valid BEFORE INSERT ON product.parse_qualifications
    FOR EACH ROW EXECUTE FUNCTION product.check_parse_free_credit_evidence();
CREATE TRIGGER parse_free_credit_reservation_valid BEFORE INSERT ON product.parse_qualification_reservations
    FOR EACH ROW EXECUTE FUNCTION product.check_parse_free_credit_evidence();
