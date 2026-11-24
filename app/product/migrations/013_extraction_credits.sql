-- Customer extraction credits share grants, pending capacity and admission
-- rates with parsing. They remain separate from finite provider allowances.
ALTER TABLE product.extractions ADD CONSTRAINT extraction_owner_document_identity
    UNIQUE (owner_key, document_id, id);
CREATE TABLE product.extraction_credit_reservations (
    run_id uuid PRIMARY KEY REFERENCES product.extractions(id),
    owner_key text NOT NULL,
    document_id uuid NOT NULL,
    grant_id uuid NOT NULL,
    credits numeric NOT NULL CHECK (credits > 0 AND credits < 'Infinity'::numeric),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (owner_key, document_id, run_id) REFERENCES product.extractions(owner_key, document_id, id),
    FOREIGN KEY (owner_key, grant_id) REFERENCES product.quota_grants(owner_key, id)
);
CREATE INDEX extraction_credits_owner_recent ON product.extraction_credit_reservations(owner_key, created_at DESC);
CREATE INDEX extraction_credits_grant ON product.extraction_credit_reservations(grant_id);
CREATE TABLE product.extraction_credit_settlements (
    run_id uuid PRIMARY KEY REFERENCES product.extraction_credit_reservations(run_id),
    outcome text NOT NULL CHECK (outcome IN ('charged','released')),
    reason text NOT NULL CHECK (reason IN ('succeeded','needs_review','failed')),
    settled_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((outcome='charged') = (reason IN ('succeeded','needs_review')))
);
CREATE TRIGGER extraction_credit_reservation_immutable BEFORE UPDATE OR DELETE ON product.extraction_credit_reservations
    FOR EACH ROW EXECUTE FUNCTION product.protect_customer_quota_record();
CREATE TRIGGER extraction_credit_settlement_immutable BEFORE UPDATE OR DELETE ON product.extraction_credit_settlements
    FOR EACH ROW EXECUTE FUNCTION product.protect_customer_quota_record();

CREATE VIEW product.customer_credit_entries AS
    SELECT 'parse'::text AS stage,r.job_id AS resource_id,r.owner_key,r.document_id,r.grant_id,r.credits,r.created_at,s.outcome,s.reason
    FROM product.quota_reservations r LEFT JOIN product.quota_settlements s USING(job_id)
    UNION ALL
    SELECT 'extract'::text AS stage,r.run_id AS resource_id,r.owner_key,r.document_id,r.grant_id,r.credits,r.created_at,s.outcome,s.reason
    FROM product.extraction_credit_reservations r LEFT JOIN product.extraction_credit_settlements s USING(run_id);

CREATE OR REPLACE FUNCTION product.check_customer_reservation() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    g product.quota_grants%ROWTYPE;
    j product.jobs%ROWTYPE;
    p jsonb;
    total numeric;
    pending integer;
    source_pages integer;
BEGIN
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
    SELECT coalesce(sum(credits),0) INTO total FROM product.customer_credit_entries
        WHERE grant_id=g.id AND (outcome IS NULL OR outcome='charged');
    SELECT count(*) INTO pending FROM product.customer_credit_entries
        WHERE owner_key=NEW.owner_key AND outcome IS NULL;
    IF total + NEW.credits > g.credits OR pending >= (p->>'max_pending_jobs')::integer THEN
        RAISE EXCEPTION 'customer quota exhausted' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION product.check_extraction_credit_reservation() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    g product.quota_grants%ROWTYPE;
    e product.extractions%ROWTYPE;
    p jsonb;
    total numeric;
    pending integer;
BEGIN
    PERFORM 1 FROM product.owners WHERE owner_key=NEW.owner_key FOR UPDATE;
    SELECT * INTO g FROM product.quota_grants WHERE id=NEW.grant_id AND owner_key=NEW.owner_key;
    SELECT * INTO e FROM product.extractions WHERE id=NEW.run_id AND owner_key=NEW.owner_key;
    SELECT payload INTO p FROM product.quota_plans WHERE plan_id=g.plan_id AND version=g.plan_version;
    IF g.id IS NULL OR e.id IS NULL OR e.document_id IS DISTINCT FROM NEW.document_id
        OR e.payload->>'status' IS DISTINCT FROM 'queued'
        OR p->>'extraction_credits_per_run' IS NULL
        OR NEW.credits IS DISTINCT FROM (p->>'extraction_credits_per_run')::numeric
        OR NOT EXISTS (SELECT 1 FROM product.owner_quota_plans a
            WHERE a.owner_key=NEW.owner_key AND a.plan_id=g.plan_id AND a.plan_version=g.plan_version)
        OR clock_timestamp() < g.period_start
        OR (g.period_end IS NOT NULL AND clock_timestamp() >= g.period_end) THEN
        RAISE EXCEPTION 'extraction reservation does not match current grant and run' USING ERRCODE = '23514';
    END IF;
    SELECT coalesce(sum(credits),0) INTO total FROM product.customer_credit_entries
        WHERE grant_id=g.id AND (outcome IS NULL OR outcome='charged');
    SELECT count(*) INTO pending FROM product.customer_credit_entries
        WHERE owner_key=NEW.owner_key AND outcome IS NULL;
    IF total + NEW.credits > g.credits OR pending >= (p->>'max_pending_jobs')::integer THEN
        RAISE EXCEPTION 'customer quota exhausted' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER extraction_credit_valid BEFORE INSERT ON product.extraction_credit_reservations
    FOR EACH ROW EXECUTE FUNCTION product.check_extraction_credit_reservation();

CREATE OR REPLACE FUNCTION product.check_customer_admission_rate() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE maximum integer; recent integer;
BEGIN
    PERFORM 1 FROM product.owners WHERE owner_key=NEW.owner_key FOR UPDATE;
    SELECT (p.payload->>'max_admissions_per_minute')::integer INTO maximum
        FROM product.quota_grants g JOIN product.quota_plans p ON (p.plan_id,p.version)=(g.plan_id,g.plan_version)
        WHERE g.id=NEW.grant_id AND g.owner_key=NEW.owner_key;
    IF maximum IS NULL OR maximum NOT BETWEEN 1 AND 1000 THEN
        RAISE EXCEPTION 'customer plan requires an explicit admission rate' USING ERRCODE='23514';
    END IF;
    NEW.created_at := clock_timestamp();
    SELECT count(*) INTO recent FROM product.customer_credit_entries
        WHERE owner_key=NEW.owner_key AND created_at > NEW.created_at - interval '1 minute';
    IF recent >= maximum THEN
        RAISE EXCEPTION 'customer admission rate exceeded' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER extraction_credit_rate_valid BEFORE INSERT ON product.extraction_credit_reservations
    FOR EACH ROW EXECUTE FUNCTION product.check_customer_admission_rate();

CREATE FUNCTION product.check_extraction_credit_settlement() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE e product.extractions%ROWTYPE;
BEGIN
    SELECT * INTO e FROM product.extractions WHERE id=NEW.run_id;
    PERFORM 1 FROM product.owners WHERE owner_key=e.owner_key FOR UPDATE;
    IF e.payload->>'status' IS DISTINCT FROM NEW.reason THEN
        RAISE EXCEPTION 'extraction settlement requires its matching terminal state' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER extraction_credit_settlement_valid BEFORE INSERT ON product.extraction_credit_settlements
    FOR EACH ROW EXECUTE FUNCTION product.check_extraction_credit_settlement();

CREATE FUNCTION product.settle_extraction_credits() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.payload->>'status' IN ('succeeded','needs_review','failed')
        AND OLD.payload->>'status' NOT IN ('succeeded','needs_review','failed')
        AND EXISTS(SELECT 1 FROM product.extraction_credit_reservations WHERE run_id=NEW.id) THEN
        INSERT INTO product.extraction_credit_settlements(run_id,outcome,reason)
        VALUES(NEW.id,CASE WHEN NEW.payload->>'status'='failed' THEN 'released' ELSE 'charged' END,NEW.payload->>'status');
    END IF;
    RETURN NULL;
END;
$$;
CREATE TRIGGER extraction_terminal_credit_settlement AFTER UPDATE OF payload ON product.extractions
    FOR EACH ROW EXECUTE FUNCTION product.settle_extraction_credits();
