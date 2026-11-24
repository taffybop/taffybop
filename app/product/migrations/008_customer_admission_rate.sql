-- Owner-wide sliding-minute admission count, including cancelled/refunded jobs.
-- Rule changes do not erase recent requests, and retries reuse the original job.
CREATE INDEX quota_reservations_owner_recent ON product.quota_reservations(owner_key, created_at DESC);

CREATE FUNCTION product.check_customer_admission_rate() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    maximum integer;
    recent integer;
BEGIN
    PERFORM 1 FROM product.owners WHERE owner_key=NEW.owner_key FOR UPDATE;
    SELECT (p.payload->>'max_admissions_per_minute')::integer INTO maximum
        FROM product.quota_grants g JOIN product.quota_plans p
        ON (p.plan_id,p.version)=(g.plan_id,g.plan_version)
        WHERE g.id=NEW.grant_id AND g.owner_key=NEW.owner_key;
    IF maximum IS NULL OR maximum NOT BETWEEN 1 AND 1000 THEN
        RAISE EXCEPTION 'customer plan requires an explicit admission rate' USING ERRCODE = '23514';
    END IF;
    -- Database time is authoritative even for trusted SQL callers.
    NEW.created_at := clock_timestamp();
    SELECT count(*) INTO recent FROM product.quota_reservations
        WHERE owner_key=NEW.owner_key AND created_at > NEW.created_at - interval '1 minute';
    IF recent >= maximum THEN
        RAISE EXCEPTION 'customer admission rate exceeded' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER quota_reservation_rate_valid BEFORE INSERT ON product.quota_reservations
    FOR EACH ROW EXECUTE FUNCTION product.check_customer_admission_rate();
