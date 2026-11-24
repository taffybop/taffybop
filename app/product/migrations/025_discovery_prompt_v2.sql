-- Version 1 remains valid and immutable. New intents may select version 2;
-- its prompt/request is bound by the existing per-run authority and ledger.
ALTER TABLE product.extractions DROP CONSTRAINT extraction_purpose_binding;
ALTER TABLE product.extractions ADD CONSTRAINT extraction_purpose_binding CHECK (
    (purpose='template' AND template_id IS NOT NULL AND template_version_id IS NOT NULL
        AND (payload->>'purpose' IS NULL OR payload->>'purpose'='template')
        AND payload->>'template_version' IS NOT NULL
        AND payload->'settings'->>'prompt_version' IS NOT NULL
        AND payload->'settings'->>'prompt_version' NOT IN ('taffybop-discover/1','taffybop-discover/2'))
    OR (purpose='discovery' AND template_id IS NULL AND template_version_id IS NULL
        AND payload->>'purpose' IS NOT DISTINCT FROM 'discovery' AND payload->>'template_version' IS NULL
        AND payload->'settings'->>'prompt_version' IS NOT NULL
        AND payload->'settings'->>'prompt_version' IN ('taffybop-discover/1','taffybop-discover/2')));
