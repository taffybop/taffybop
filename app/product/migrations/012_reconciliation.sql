CREATE TABLE product.submission_reconciliations (
    job_id uuid PRIMARY KEY REFERENCES product.worker_executions(job_id),
    provider_job_id text NOT NULL,
    evidence_sha256 text NOT NULL CHECK (evidence_sha256 ~ '^[0-9a-f]{64}$'),
    operator_reference text NOT NULL CHECK (length(operator_reference) BETWEEN 8 AND 200),
    reconciled_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE FUNCTION product.protect_reconciliation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'submission reconciliation evidence is immutable' USING ERRCODE = '23514';
END;
$$;
CREATE TRIGGER reconciliation_immutable BEFORE UPDATE OR DELETE ON product.submission_reconciliations
    FOR EACH ROW EXECUTE FUNCTION product.protect_reconciliation();
