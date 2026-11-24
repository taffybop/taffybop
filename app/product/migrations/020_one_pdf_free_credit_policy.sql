-- Separate finite one-PDF policy. Existing immutable approvals and the prior
-- hard-ceiling/two-page policies are unchanged; no budget is created here.
ALTER TABLE product.parse_qualifications DROP CONSTRAINT parse_qualification_policy_v2;
ALTER TABLE product.parse_qualifications ADD CONSTRAINT parse_qualification_policy_v3
    CHECK (((payload->>'policy') IN ('hard-cumulative-100-credits-zero-paid/v1',
        'app-reserved-free-credits-zero-paid/v1',
        'app-reserved-one-pdf-five-pages-zero-paid/v1')) IS TRUE);

CREATE FUNCTION product.valid_one_pdf_free_credit_scope(a jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $$
    SELECT (
        a ?& ARRAY['source_sha256','account_observed_at','initial_free_credit_balance',
            'free_or_prepaid_account_verified','no_payment_method_verified','auto_reload_disabled_verified',
            'pause_on_exhaustion_verified','user_accepted_estimate_overshoot',
            'account_condition_reference','account_condition_evidence_sha256']
        AND NOT (a ?| ARRAY['billing_assurance_reference','billing_assurance_evidence_sha256'])
        AND jsonb_typeof(a->'source_sha256') IS NOT DISTINCT FROM 'string'
        AND (a->>'source_sha256') ~ '^[0-9a-f]{64}$'
        AND a->'free_or_prepaid_account_verified' IS NOT DISTINCT FROM 'true'::jsonb
        AND a->'no_payment_method_verified' IS NOT DISTINCT FROM 'true'::jsonb
        AND a->'auto_reload_disabled_verified' IS NOT DISTINCT FROM 'true'::jsonb
        AND a->'pause_on_exhaustion_verified' IS NOT DISTINCT FROM 'true'::jsonb
        AND a->'user_accepted_estimate_overshoot' IS NOT DISTINCT FROM 'true'::jsonb
        AND jsonb_typeof(a->'account_observed_at') IS NOT DISTINCT FROM 'string'
        AND (a->>'account_observed_at')::timestamptz <= (a->>'approved_at')::timestamptz
        AND (a->>'account_observed_at')::timestamptz >= (a->>'approved_at')::timestamptz - interval '60 minutes'
        AND (a->>'initial_free_credit_balance')::numeric >= (a->>'credit_ceiling')::numeric
        AND (a->>'initial_free_credit_balance')::numeric <= 1000000000000
        AND jsonb_typeof(a->'account_condition_reference') IS NOT DISTINCT FROM 'string'
        AND length(a->>'account_condition_reference') BETWEEN 8 AND 200
        AND (a->>'account_condition_evidence_sha256') ~ '^[0-9a-f]{64}$'
        AND a->'max_jobs' IS NOT DISTINCT FROM '1'::jsonb
        AND jsonb_array_length(a->'job_ids') = 1
        AND (a->'settings'->>'max_pages')::integer BETWEEN 1 AND 5
        AND a->'max_pages' IS NOT DISTINCT FROM a->'settings'->'max_pages'
        AND a->'settings' = jsonb_build_object('provider','llamaparse','adapter_version','llamaparse-v2/1',
            'mode','cost_effective','requested_version','2026-09-28',
            'max_pages',(a->'settings'->>'max_pages')::integer)
        AND (a->>'per_job_credit_reservation')::numeric >= 3 * (a->>'max_pages')::integer
        AND a->>'recorded_operator_attestation' IS NOT DISTINCT FROM
            'I independently verified explicit user authorization accepting this finite application-reservation policy and estimated-credit overshoot for the exact account, credential, jobs and settings. I verified a recent free/prepaid credit balance covering the application reservation budget, no payment method, auto-reload disabled and pause-on-exhaustion enabled. The user accepts that these reservations are not a provider-enforced final-credit ceiling and final credits may exceed them. Paid-charge authorization remains zero; no paid upgrade, top-up, additional job or automatic resubmission is authorized. This separate authorization covers exactly one source-hash-bound PDF job of at most five pages.'
    ) IS TRUE;
$$;

-- Retain the exact installed v2 evidence expression for the existing policies.
-- Its ELSE false rejects this new discriminator, which gets its own predicate.
DO $$
DECLARE previous_expression text;
BEGIN
    SELECT pg_get_expr(conbin,conrelid) INTO previous_expression FROM pg_constraint
        WHERE conrelid='product.parse_qualifications'::regclass
          AND conname='parse_qualification_policy_evidence_v2' AND contype='c';
    IF previous_expression IS NULL THEN
        RAISE EXCEPTION 'Expected the frozen v2 qualification evidence constraint';
    END IF;
    ALTER TABLE product.parse_qualifications DROP CONSTRAINT parse_qualification_policy_evidence_v2;
    EXECUTE format('ALTER TABLE product.parse_qualifications ADD CONSTRAINT parse_qualification_policy_evidence_v3
        CHECK ((%s) OR ((payload->>''policy'')=''app-reserved-one-pdf-five-pages-zero-paid/v1''
        AND product.valid_one_pdf_free_credit_scope(payload)))', previous_expression);
END;
$$;

CREATE OR REPLACE FUNCTION product.check_parse_free_credit_evidence() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE a jsonb; source record;
BEGIN
    IF TG_TABLE_NAME='parse_qualifications' THEN
        a := NEW.payload;
    ELSE
        SELECT payload INTO a FROM product.parse_qualifications WHERE id=NEW.qualification_id;
    END IF;
    IF a->>'policy' IN ('app-reserved-free-credits-zero-paid/v1','app-reserved-one-pdf-five-pages-zero-paid/v1')
       AND NOT (((a->>'account_observed_at')::timestamptz BETWEEN clock_timestamp()-interval '60 minutes' AND clock_timestamp()) IS TRUE) THEN
        RAISE EXCEPTION 'Recent free-credit account evidence is required for new registration and submission' USING ERRCODE='23514';
    END IF;
    IF a->>'policy'='app-reserved-one-pdf-five-pages-zero-paid/v1' THEN
        IF NOT (((a->>'approved_at')::timestamptz<=clock_timestamp()
                 AND (a->>'expires_at')::timestamptz>clock_timestamp()) IS TRUE) THEN
            RAISE EXCEPTION 'One-PDF approval must be active for registration and submission' USING ERRCODE='23514';
        END IF;
        SELECT j.id,j.owner_key,j.payload,d.state,d.expires_at,d.page_count,f.media_type,f.sha256 INTO source
            FROM product.jobs j JOIN product.documents d ON (d.owner_key,d.id)=(j.owner_key,j.document_id)
            JOIN product.artifacts f ON (f.owner_key,f.id)=(d.owner_key,d.source_artifact_id)
            WHERE j.id=(a->'job_ids'->>0)::uuid;
        IF source.id IS NULL OR source.owner_key IS DISTINCT FROM a->>'owner_key'
           OR source.media_type IS DISTINCT FROM 'application/pdf' OR source.sha256 IS DISTINCT FROM a->>'source_sha256'
           OR source.page_count NOT BETWEEN 1 AND (a->>'max_pages')::integer
           OR source.state IS DISTINCT FROM 'active' OR source.expires_at<=clock_timestamp()
           OR source.payload->'settings' IS DISTINCT FROM a->'settings'
           OR source.payload->>'status' IS DISTINCT FROM 'queued'
           OR NOT EXISTS (SELECT 1 FROM product.quota_reservations q WHERE q.job_id=source.id) THEN
            RAISE EXCEPTION 'One-PDF qualification must bind the exact active source and queued job' USING ERRCODE='23514';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
