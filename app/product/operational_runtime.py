"""Normal owned-document admission under explicit standing provider policies.

The API never loads provider keys or dispatches inference. It verifies the
registered operating policy, persists ordinary jobs, and wakes a separate worker.
Historical finite test scopes are neither changed nor used here.
"""

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import time
from uuid import UUID

from app.product.api import ParseAdmission
from app.product.contracts import ParseSettings
from app.product.extraction_admission import (
    ExtractionAdmission, ExtractionReadiness, ExtractionSourceClassification,
    resolve_extraction_admission,
)
from app.product.extraction_models import ExtractionSettings
from app.product.quotas import QuotaPlan, assign_plan, register_plan
from app.product.retention import ResourcePolicy, assign_resource_policy, register_resource_policy

PLAN_ID = "connected-provider-workspace"
RESOURCE_ID = "connected-provider-workspace"
PARSE_SETTINGS = ParseSettings(mode="cost_effective", requested_version="2026-09-28", max_pages=10)
EXTRACTION_SETTINGS = tuple(ExtractionSettings(provider="sarvam", model=model,
    adapter_version=adapter, prompt_version="taffybop-extract/2", max_input_chars=24000, max_output_tokens=4096)
    for model, adapter in (("gemma4", "sarvam-gemma4-text/1"), ("sarvam-105b", "sarvam-105b-text/1")))


def register_workspace_rules(database):
    # Internal capacity bookkeeping, never a price, purchased balance or promise
    # of provider credits. The global provider ledger owns actual dispatch funds.
    register_plan(database, QuotaPlan(plan_id=PLAN_ID, version=1, credit_limit="1000000000",
        period="nonrenewing", rule_version="connected-provider-accounting/v1",
        credits_per_page={"cost_effective": "1"}, extraction_credits_per_run="1",
        max_pending_jobs=10, max_admissions_per_minute=60, max_pages_per_document=10))
    register_resource_policy(database, ResourcePolicy(policy_id=RESOURCE_ID, version=1,
        max_storage_bytes=10 * 1024**3, max_templates=10000, retention_days=365))


@dataclass(frozen=True)
class OperationalReadiness(ExtractionReadiness):
    def public(self):
        value = super().public()
        value.update(execution_mode="operational", execution_authorized=self.readiness == "ready",
                     expires_at=None, classification_source="document_structure" if self.classification else None)
        return value


class OperationalRuntime:
    """Explicit server assembly; no environment flag or request can enable it."""

    def __init__(self, database, *, llama_policy_id: UUID, sarvam_policy_id: UUID, wake_path: Path):
        self.database = database
        self.policy_ids = {"llamaparse": llama_policy_id, "sarvam": sarvam_policy_id}
        self.wake_path = wake_path
        if (not wake_path.is_absolute() or wake_path.parent.is_symlink() or not wake_path.parent.is_dir()
                or wake_path.parent.stat().st_mode & 0o077):
            raise ValueError("The worker notification directory must be private")

    def policy_status(self, provider):
        from app.product.operational_policy import operational_policy_status
        return operational_policy_status(self.database, self.policy_ids[provider])

    def ensure_owner(self, owner):
        # Called after verified OIDC authentication, never using an email as a
        # workspace key. Only recognized development assignments are upgraded;
        # a future customer plan/resource policy must survive ordinary sign-in.
        with self.database.connect() as conn:
            conn.execute("SELECT 1 FROM product.owners WHERE owner_key=%s FOR UPDATE", (owner,))
            profile = conn.execute("SELECT email_verified FROM product.identity_profiles WHERE owner_key=%s",
                                   (owner,)).fetchone()
            if not profile or profile["email_verified"] is not True:
                raise ValueError("A verified account is required")
            plan = conn.execute("""SELECT a.plan_id,a.plan_version,p.payload FROM product.owner_quota_plans a
                JOIN product.quota_plans p ON (p.plan_id,p.version)=(a.plan_id,a.plan_version)
                WHERE a.owner_key=%s""", (owner,)).fetchone()
            if plan is None:
                conn.execute("""INSERT INTO product.owner_quota_plans(owner_key,plan_id,plan_version)
                    VALUES(%s,%s,1) ON CONFLICT(owner_key) DO NOTHING""", (owner, PLAN_ID))
            elif (plan["plan_id"].startswith("hosted-e2e-")
                  and plan["payload"].get("rule_version") == "test-units-not-provider-money/v1"):
                conn.execute("""UPDATE product.owner_quota_plans SET plan_id=%s,plan_version=1,
                    assigned_at=clock_timestamp() WHERE owner_key=%s AND plan_id=%s AND plan_version=%s""",
                    (PLAN_ID, owner, plan["plan_id"], plan["plan_version"]))
            resource = conn.execute("""SELECT a.policy_id,a.policy_version,p.payload AS quota_plan
                FROM product.owner_resource_policies a LEFT JOIN product.quota_plans p
                ON (p.plan_id,p.version)=(a.policy_id,a.policy_version) WHERE a.owner_key=%s""", (owner,)).fetchone()
            if resource is None:
                conn.execute("""INSERT INTO product.owner_resource_policies(owner_key,policy_id,policy_version)
                    VALUES(%s,%s,1) ON CONFLICT(owner_key) DO NOTHING""", (owner, RESOURCE_ID))
            elif (resource["policy_id"].startswith("hosted-e2e-")
                  and (resource["quota_plan"] or {}).get("rule_version") == "test-units-not-provider-money/v1"):
                conn.execute("""UPDATE product.owner_resource_policies SET policy_id=%s,policy_version=1
                    WHERE owner_key=%s AND policy_id=%s AND policy_version=%s""",
                    (RESOURCE_ID, owner, resource["policy_id"], resource["policy_version"]))

    def prepare_existing_owners(self):
        register_workspace_rules(self.database)
        with self.database.connect() as conn:
            owners = conn.execute("SELECT owner_key FROM product.identity_profiles WHERE email_verified=true").fetchall()
        for row in owners:
            self.ensure_owner(row["owner_key"])
        return len(owners)

    def parse_admission(self, owner):
        status = self.policy_status("llamaparse")
        if not status["enabled"]:
            return None
        return ParseAdmission(owners=frozenset({owner}), settings=(PARSE_SETTINGS,),
                              expires_at=datetime.fromisoformat(status["valid_until"]))

    def parse_disabled_reason(self):
        status = self.policy_status("llamaparse")
        if status.get("halted_reason"):
            return "Parsing is paused while an earlier request is checked. Your saved documents remain available."
        if status.get("remaining_credits") is not None and float(status["remaining_credits"]) <= 0:
            return "The connected parsing account has no available credits."
        return "The parsing service is temporarily unavailable. Please try again later."

    def extraction_route(self, repository, owner, parse_result_id, selected_model=None):
        # Resolve ownership before exposing any account availability information.
        parsed = repository.get_parse_result(owner, parse_result_id) if parse_result_id else None
        document = repository.get_document(owner, parsed.document_id) if parsed else None
        status = self.policy_status("sarvam")
        models = tuple(item.model for item in EXTRACTION_SETTINGS)
        if not status["enabled"]:
            return OperationalReadiness("blocked", "provider_unavailable",
                "The extraction service is temporarily unavailable. Your saved results remain available.",
                available_models=models)
        if parsed is None:
            return OperationalReadiness("blocked", "select_parse", "Choose a document with a completed parse.",
                                        available_models=models)
        pages = tuple(parsed.text.pages or ()) + tuple(parsed.markdown.pages or ())
        text = "\n".join(page.content for page in pages)
        complex_source = (document.source.media_type.startswith("image/") or document.page_count > 1
                          or len(text) > 6000 or bool(re.search(
                              r"clinical|adverse event|balance sheet|cash flow|financial statement|study protocol",
                              text, re.IGNORECASE)))
        classification = "complex" if complex_source else "simple"
        admission = ExtractionAdmission(owners=frozenset({owner}), settings=EXTRACTION_SETTINGS,
            sources=(ExtractionSourceClassification(source_sha256=document.source.sha256,
                       classification=classification, visual_required=False),),
            expires_at=datetime.fromisoformat(status["valid_until"]))
        route = resolve_extraction_admission(admission, repository, owner, parse_result_id, selected_model)
        reason = ("Ready to extract from the saved document." if route.readiness == "ready" else route.reason)
        return OperationalReadiness(**{**route.__dict__, "reason": reason})

    def wake(self):
        # Notification failure cannot undo a committed job or cause a replay.
        # The worker independently recovers the durable queue every ten minutes.
        try:
            fd = os.open(self.wake_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(str(time.time_ns()).encode())
                stream.flush()
                os.fsync(stream.fileno())
        except OSError:
            import logging
            logging.getLogger(__name__).warning("Worker notification unavailable; durable queue retained")
