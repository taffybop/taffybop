-- JSON objects do not promise author insertion order. Preserve explicit ordered
-- property arrays per immutable version, including nested repeating-row schemas.
-- Old versions use the only order retained by their existing jsonb value.
CREATE FUNCTION product.template_property_order(schema_value jsonb, location text DEFAULT '') RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE result jsonb := '{}'::jsonb; property record; names jsonb;
BEGIN
    IF schema_value->>'type'='object' THEN
        SELECT jsonb_agg(name ORDER BY ordinal) INTO names
            FROM jsonb_object_keys(schema_value->'properties') WITH ORDINALITY AS keys(name,ordinal);
        result := jsonb_build_object(location,coalesce(names,'[]'::jsonb));
        FOR property IN SELECT * FROM jsonb_each(schema_value->'properties') LOOP
            result := result || product.template_property_order(property.value, location || '/properties/' || property.key);
        END LOOP;
    ELSIF schema_value->>'type'='array' THEN
        result := product.template_property_order(schema_value->'items',location || '/items');
    END IF;
    RETURN result;
END;
$$;

CREATE TABLE product.template_property_orders (
    version_id uuid PRIMARY KEY REFERENCES product.template_versions(id),
    property_order jsonb NOT NULL CHECK(jsonb_typeof(property_order)='object')
);
INSERT INTO product.template_property_orders(version_id,property_order)
    SELECT id,product.template_property_order(json_schema) FROM product.template_versions;
ALTER TABLE product.template_versions ADD CONSTRAINT template_property_order_required
    FOREIGN KEY(id) REFERENCES product.template_property_orders(version_id) DEFERRABLE INITIALLY DEFERRED;

CREATE FUNCTION product.check_template_property_order() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE expected jsonb; item record; actual jsonb;
BEGIN
    SELECT product.template_property_order(json_schema) INTO expected FROM product.template_versions WHERE id=NEW.version_id;
    IF expected IS NULL OR (SELECT count(*) FROM jsonb_object_keys(expected)) <> (SELECT count(*) FROM jsonb_object_keys(NEW.property_order)) THEN
        RAISE EXCEPTION 'template property order must match its immutable schema' USING ERRCODE='23514';
    END IF;
    FOR item IN SELECT * FROM jsonb_each(expected) LOOP
        actual := NEW.property_order->item.key;
        IF actual IS NULL OR jsonb_typeof(actual)<>'array' OR jsonb_array_length(actual)<>jsonb_array_length(item.value)
            OR NOT actual @> item.value OR NOT item.value @> actual THEN
            RAISE EXCEPTION 'template property order must name each field once' USING ERRCODE='23514';
        END IF;
    END LOOP;
    RETURN NEW;
END;
$$;
CREATE TRIGGER template_property_order_valid BEFORE INSERT ON product.template_property_orders
    FOR EACH ROW EXECUTE FUNCTION product.check_template_property_order();
CREATE TRIGGER template_property_order_immutable BEFORE UPDATE OR DELETE ON product.template_property_orders
    FOR EACH ROW EXECUTE FUNCTION product.protect_customer_quota_record();
