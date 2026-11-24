-- PX3-01: private owner-scoped templates with append-only schema versions.
CREATE TABLE product.templates (
    id uuid PRIMARY KEY,
    owner_key text NOT NULL REFERENCES product.owners(owner_key),
    current_version integer NOT NULL CHECK (current_version >= 1),
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL CHECK (updated_at >= created_at),
    archived_at timestamptz CHECK (archived_at >= created_at),
    UNIQUE (owner_key, id)
);

CREATE TABLE product.template_versions (
    id uuid PRIMARY KEY,
    owner_key text NOT NULL,
    template_id uuid NOT NULL,
    version integer NOT NULL CHECK (version >= 1),
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 120),
    description text NOT NULL CHECK (length(description) <= 2000),
    json_schema jsonb NOT NULL CHECK (jsonb_typeof(json_schema) = 'object'),
    schema_sha256 text NOT NULL CHECK (schema_sha256 ~ '^[a-f0-9]{64}$'),
    created_at timestamptz NOT NULL,
    UNIQUE (owner_key, template_id, version),
    UNIQUE (owner_key, template_id, id),
    FOREIGN KEY (owner_key, template_id) REFERENCES product.templates(owner_key, id)
);
ALTER TABLE product.templates ADD CONSTRAINT template_current_version_fk
    FOREIGN KEY (owner_key, id, current_version)
    REFERENCES product.template_versions(owner_key, template_id, version)
    DEFERRABLE INITIALLY DEFERRED;

CREATE INDEX templates_owner_history ON product.templates(owner_key, created_at DESC, id DESC)
    WHERE archived_at IS NULL;

CREATE FUNCTION product.protect_template() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_TABLE_NAME = 'template_versions' THEN
        RAISE EXCEPTION 'template versions are immutable' USING ERRCODE = '23514';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'templates must be archived, not deleted' USING ERRCODE = '23514';
    END IF;
    IF ROW(NEW.id, NEW.owner_key, NEW.created_at) IS DISTINCT FROM ROW(OLD.id, OLD.owner_key, OLD.created_at)
       OR OLD.archived_at IS NOT NULL
       OR NEW.current_version NOT IN (OLD.current_version, OLD.current_version + 1)
       OR NEW.updated_at < OLD.updated_at THEN
        RAISE EXCEPTION 'template identity and archived state are immutable' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER template_identity BEFORE UPDATE OR DELETE ON product.templates
    FOR EACH ROW EXECUTE FUNCTION product.protect_template();
CREATE TRIGGER template_version_immutable BEFORE UPDATE OR DELETE ON product.template_versions
    FOR EACH ROW EXECUTE FUNCTION product.protect_template();
