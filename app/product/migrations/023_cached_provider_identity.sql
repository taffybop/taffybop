-- Providers may return one cached upstream ID for independently admitted copies
-- of the exact same source and configuration. Local jobs/results stay distinct.
ALTER TABLE product.worker_executions DROP CONSTRAINT worker_executions_provider_job_id_key;
CREATE INDEX worker_provider_identity_lookup ON product.worker_executions(provider_job_id)
 WHERE provider_job_id IS NOT NULL;

CREATE FUNCTION product.canonical_llama_account_reference(value text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT AS $$
 SELECT CASE WHEN value ~ '^llamacloud-organization-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
 THEN substring(value FROM 25) ELSE value END;
$$;

CREATE FUNCTION product.check_cached_provider_identity() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE current_binding record; previous_binding record;
BEGIN
 IF NEW.provider_job_id IS NULL THEN RETURN NEW; END IF;
 IF TG_OP='UPDATE' AND NEW.provider_job_id IS NOT DISTINCT FROM OLD.provider_job_id THEN RETURN NEW; END IF;
 IF current_setting('transaction_isolation') IS DISTINCT FROM 'read committed' THEN
 RAISE EXCEPTION 'Provider identity assignment requires read committed isolation' USING ERRCODE='23514'; END IF;
 PERFORM pg_advisory_xact_lock(729041,103);
 IF NOT EXISTS(SELECT 1 FROM product.worker_executions WHERE provider_job_id=NEW.provider_job_id AND job_id<>NEW.job_id)
 THEN RETURN NEW; END IF;
 SELECT j.owner_key,d.display_name,j.payload->'settings' AS settings,a.sha256,a.size_bytes,a.media_type,
   q.payload->>'provider' AS provider,q.payload->>'credential_sha256' AS credential,
   product.canonical_llama_account_reference(q.payload->>'account_reference') AS account
 INTO current_binding FROM product.jobs j
 JOIN product.documents d ON (d.owner_key,d.id)=(j.owner_key,j.document_id)
 JOIN product.artifacts a ON (a.owner_key,a.id)=(d.owner_key,d.source_artifact_id)
 JOIN product.parse_qualification_reservations r ON r.job_id=j.id
 JOIN product.parse_qualifications q ON q.id=r.qualification_id WHERE j.id=NEW.job_id;
 IF current_binding.owner_key IS NULL OR current_binding.provider IS DISTINCT FROM 'llamaparse'
   OR current_binding.credential IS NULL OR current_binding.account IS NULL THEN
 RAISE EXCEPTION 'Cached provider identity requires an exact registered account/source binding' USING ERRCODE='23514'; END IF;
 FOR previous_binding IN
 SELECT e.job_id,j.owner_key,d.display_name,j.payload->'settings' AS settings,a.sha256,a.size_bytes,a.media_type,
   q.payload->>'provider' AS provider,q.payload->>'credential_sha256' AS credential,
   product.canonical_llama_account_reference(q.payload->>'account_reference') AS account
 FROM product.worker_executions e JOIN product.jobs j ON j.id=e.job_id
 JOIN product.documents d ON (d.owner_key,d.id)=(j.owner_key,j.document_id)
 JOIN product.artifacts a ON (a.owner_key,a.id)=(d.owner_key,d.source_artifact_id)
 LEFT JOIN product.parse_qualification_reservations r ON r.job_id=j.id
 LEFT JOIN product.parse_qualifications q ON q.id=r.qualification_id
 WHERE e.provider_job_id=NEW.provider_job_id AND e.job_id<>NEW.job_id
 LOOP
   IF previous_binding.owner_key IS DISTINCT FROM current_binding.owner_key
     OR previous_binding.display_name IS DISTINCT FROM current_binding.display_name
     OR previous_binding.provider IS DISTINCT FROM current_binding.provider
     OR previous_binding.credential IS DISTINCT FROM current_binding.credential
     OR previous_binding.account IS DISTINCT FROM current_binding.account
     OR previous_binding.settings IS DISTINCT FROM current_binding.settings
     OR previous_binding.sha256 IS DISTINCT FROM current_binding.sha256
     OR previous_binding.size_bytes IS DISTINCT FROM current_binding.size_bytes
     OR previous_binding.media_type IS DISTINCT FROM current_binding.media_type THEN
   RAISE EXCEPTION 'Cached provider identity conflicts with account/source/configuration' USING ERRCODE='23514'; END IF;
 END LOOP;
 RETURN NEW;
END; $$;
CREATE TRIGGER worker_cached_identity_valid BEFORE INSERT OR UPDATE OF provider_job_id ON product.worker_executions
 FOR EACH ROW EXECUTE FUNCTION product.check_cached_provider_identity();
