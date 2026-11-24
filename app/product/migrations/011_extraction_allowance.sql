-- Finite extraction qualification envelopes, independent of customer credits.
-- These bound local requested work, not the upstream provider's final invoice.
CREATE TABLE product.extraction_allowances (
    id uuid PRIMARY KEY,
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((payload->>'id') IS NOT DISTINCT FROM id::text)
);
CREATE TABLE product.extraction_allowance_reservations (
    run_id uuid PRIMARY KEY REFERENCES product.extractions(id),
    allowance_id uuid NOT NULL REFERENCES product.extraction_allowances(id),
    input_chars integer NOT NULL CHECK (input_chars > 0),
    output_tokens integer NOT NULL CHECK (output_tokens > 0),
    reserved_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE FUNCTION product.protect_extraction_allowance() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'finite extraction allowances and attempts are immutable' USING ERRCODE = '23514';
END;
$$;
CREATE TRIGGER extraction_allowance_immutable BEFORE UPDATE OR DELETE ON product.extraction_allowances
    FOR EACH ROW EXECUTE FUNCTION product.protect_extraction_allowance();
CREATE TRIGGER extraction_allowance_reservation_immutable BEFORE UPDATE OR DELETE ON product.extraction_allowance_reservations
    FOR EACH ROW EXECUTE FUNCTION product.protect_extraction_allowance();
