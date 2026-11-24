-- PX2-04: TaffyBop customer entitlements, independent of upstream billing.
CREATE TABLE product.quota_plans (
    plan_id text NOT NULL CHECK (plan_id ~ '^[a-z][a-z0-9_-]{0,63}$'),
    version integer NOT NULL CHECK (version > 0),
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    PRIMARY KEY (plan_id, version),
    CHECK (payload->>'plan_id' IS NOT DISTINCT FROM plan_id),
    CHECK ((payload->>'version')::integer IS NOT DISTINCT FROM version)
);

CREATE TABLE product.owner_quota_plans (
    owner_key text PRIMARY KEY REFERENCES product.owners(owner_key),
    plan_id text NOT NULL,
    plan_version integer NOT NULL,
    assigned_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (plan_id, plan_version) REFERENCES product.quota_plans(plan_id, version)
);

CREATE TABLE product.quota_grants (
    id uuid PRIMARY KEY,
    owner_key text NOT NULL REFERENCES product.owners(owner_key),
    plan_id text NOT NULL,
    plan_version integer NOT NULL,
    period_start timestamptz NOT NULL CHECK (isfinite(period_start)),
    period_end timestamptz CHECK (isfinite(period_end) AND period_end > period_start),
    credits numeric NOT NULL CHECK (credits >= 0 AND credits < 'Infinity'::numeric),
    UNIQUE (owner_key, plan_id, plan_version, period_start),
    UNIQUE (owner_key, id),
    FOREIGN KEY (plan_id, plan_version) REFERENCES product.quota_plans(plan_id, version)
);

CREATE TABLE product.quota_reservations (
    job_id uuid PRIMARY KEY REFERENCES product.jobs(id),
    owner_key text NOT NULL,
    document_id uuid NOT NULL,
    grant_id uuid NOT NULL,
    pages integer NOT NULL CHECK (pages BETWEEN 1 AND 10),
    credits numeric NOT NULL CHECK (credits > 0 AND credits < 'Infinity'::numeric),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (owner_key, grant_id) REFERENCES product.quota_grants(owner_key, id),
    FOREIGN KEY (owner_key, document_id, job_id) REFERENCES product.jobs(owner_key, document_id, id)
);
CREATE INDEX quota_reservations_grant ON product.quota_reservations(grant_id);
CREATE INDEX quota_reservations_owner ON product.quota_reservations(owner_key);

CREATE TABLE product.quota_settlements (
    job_id uuid PRIMARY KEY REFERENCES product.quota_reservations(job_id),
    outcome text NOT NULL CHECK (outcome IN ('charged', 'released')),
    reason text NOT NULL CHECK (reason IN ('succeeded', 'failed', 'cancelled')),
    settled_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((outcome = 'charged') = (reason = 'succeeded'))
);

CREATE FUNCTION product.protect_customer_quota_record() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'customer quota history is immutable' USING ERRCODE = '23514';
END;
$$;
CREATE TRIGGER quota_plan_immutable BEFORE UPDATE OR DELETE ON product.quota_plans
    FOR EACH ROW EXECUTE FUNCTION product.protect_customer_quota_record();
CREATE TRIGGER quota_grant_immutable BEFORE UPDATE OR DELETE ON product.quota_grants
    FOR EACH ROW EXECUTE FUNCTION product.protect_customer_quota_record();
CREATE TRIGGER quota_reservation_immutable BEFORE UPDATE OR DELETE ON product.quota_reservations
    FOR EACH ROW EXECUTE FUNCTION product.protect_customer_quota_record();
CREATE TRIGGER quota_settlement_immutable BEFORE UPDATE OR DELETE ON product.quota_settlements
    FOR EACH ROW EXECUTE FUNCTION product.protect_customer_quota_record();

CREATE FUNCTION product.check_customer_grant() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    p jsonb;
    start_utc timestamp;
    expected_end timestamptz;
BEGIN
    SELECT payload INTO p FROM product.quota_plans WHERE plan_id=NEW.plan_id AND version=NEW.plan_version;
    start_utc := NEW.period_start AT TIME ZONE 'UTC';
    IF p IS NULL OR NEW.credits IS DISTINCT FROM (p->>'credit_limit')::numeric THEN
        RAISE EXCEPTION 'customer grant must match its immutable plan' USING ERRCODE = '23514';
    END IF;
    IF p->>'period' = 'nonrenewing' THEN
        IF NEW.period_start <> '1970-01-01 00:00:00+00'::timestamptz OR NEW.period_end IS NOT NULL THEN
            RAISE EXCEPTION 'nonrenewing grant cannot be reset' USING ERRCODE = '23514';
        END IF;
    ELSE
        IF p->>'period' = 'daily' AND start_utc = date_trunc('day',start_utc) THEN
            expected_end := (start_utc + interval '1 day') AT TIME ZONE 'UTC';
        ELSIF p->>'period' = 'monthly' AND start_utc = date_trunc('month',start_utc) THEN
            expected_end := (start_utc + interval '1 month') AT TIME ZONE 'UTC';
        ELSE
            RAISE EXCEPTION 'customer period must use UTC calendar boundaries' USING ERRCODE = '23514';
        END IF;
        IF NEW.period_end IS DISTINCT FROM expected_end THEN
            RAISE EXCEPTION 'customer period end does not match its plan' USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER quota_grant_valid BEFORE INSERT ON product.quota_grants
    FOR EACH ROW EXECUTE FUNCTION product.check_customer_grant();

CREATE FUNCTION product.check_customer_reservation() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    g product.quota_grants%ROWTYPE;
    j product.jobs%ROWTYPE;
    p jsonb;
    total numeric;
    pending integer;
    source_pages integer;
BEGIN
    -- Same owner row serializes assignment, admission and settlement.
    PERFORM 1 FROM product.owners WHERE owner_key=NEW.owner_key FOR UPDATE;
    SELECT * INTO g FROM product.quota_grants WHERE id=NEW.grant_id AND owner_key=NEW.owner_key;
    SELECT * INTO j FROM product.jobs WHERE id=NEW.job_id AND owner_key=NEW.owner_key;
    SELECT payload INTO p FROM product.quota_plans WHERE plan_id=g.plan_id AND version=g.plan_version;
    SELECT page_count INTO source_pages FROM product.documents WHERE id=j.document_id;
    IF g.id IS NULL OR j.id IS NULL OR j.document_id IS DISTINCT FROM NEW.document_id
        OR j.payload->>'status' IS DISTINCT FROM 'queued'
        OR NEW.pages IS DISTINCT FROM source_pages
        OR NEW.pages > (p->>'max_pages_per_document')::integer
        OR NOT (p->'credits_per_page' ? (j.payload->'settings'->>'mode'))
        OR NEW.credits IS DISTINCT FROM NEW.pages * (p->'credits_per_page'->>(j.payload->'settings'->>'mode'))::numeric
        OR NOT EXISTS (SELECT 1 FROM product.owner_quota_plans a
            WHERE a.owner_key=NEW.owner_key AND a.plan_id=g.plan_id AND a.plan_version=g.plan_version)
        OR clock_timestamp() < g.period_start
        OR (g.period_end IS NOT NULL AND clock_timestamp() >= g.period_end) THEN
        RAISE EXCEPTION 'customer reservation does not match current grant and job' USING ERRCODE = '23514';
    END IF;
    SELECT coalesce(sum(r.credits),0) INTO total FROM product.quota_reservations r
        LEFT JOIN product.quota_settlements s USING(job_id)
        WHERE r.grant_id=g.id AND (s.outcome IS NULL OR s.outcome='charged');
    SELECT count(*) INTO pending FROM product.quota_reservations r
        LEFT JOIN product.quota_settlements s USING(job_id)
        WHERE r.owner_key=NEW.owner_key AND s.job_id IS NULL;
    IF total + NEW.credits > g.credits OR pending >= (p->>'max_pending_jobs')::integer THEN
        RAISE EXCEPTION 'customer quota exhausted' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER quota_reservation_valid BEFORE INSERT ON product.quota_reservations
    FOR EACH ROW EXECUTE FUNCTION product.check_customer_reservation();

CREATE FUNCTION product.check_customer_settlement() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    j product.jobs%ROWTYPE;
BEGIN
    SELECT * INTO j FROM product.jobs WHERE id=NEW.job_id;
    PERFORM 1 FROM product.owners WHERE owner_key=j.owner_key FOR UPDATE;
    IF j.payload->>'status' IS DISTINCT FROM NEW.reason THEN
        RAISE EXCEPTION 'customer settlement requires matching terminal job' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER quota_settlement_valid BEFORE INSERT ON product.quota_settlements
    FOR EACH ROW EXECUTE FUNCTION product.check_customer_settlement();
