"""One new, explicit hosted development flow; never production activation.

The immutable private scope is supplied only after current account review. This
module does nothing on import. It preserves the existing hosted database, object
prefix, deletion ledger and TLS gate, and never migrates or copies a database.
Registration, dispatch and serving are separate operator actions. A completed or
ambiguous attempt cannot be replenished by restarting this runner.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import fcntl
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import re
import stat
import time
from typing import Annotated, Literal
from uuid import UUID, uuid4

from dotenv import dotenv_values
from pydantic import AwareDatetime, Field, StringConstraints, model_validator

from app.product import hosted_development as hosted
from app.product.contracts import Contract, ParseSettings
from app.product.database import Database
from app.product.extraction_models import ExtractionSettings


SOURCE_SHA256 = "aa15bfe1c983fc84aaac8f358b04c086ba13df00fde36f41c663c0aa6b3f444f"
SCHEMA_SHA256 = "77dca21ee66b581d2486c56931f04bd8ca6c7c6e7bd95d93786ddc828a517caf"
SOURCE_SIZE = 2518
Digest = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")]
Owner = Annotated[str, StringConstraints(strict=True, pattern=r"^oidc:[0-9a-f]{64}$")]
Reference = Annotated[str, StringConstraints(strict=True, min_length=8, max_length=300)]


def now():
    return datetime.now(timezone.utc)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()


def digest(value):
    return sha256(value).hexdigest()


def settings():
    return (ParseSettings(mode="cost_effective", requested_version="2026-09-28", max_pages=1),
            ExtractionSettings(provider="sarvam", model="sarvam-105b", adapter_version="sarvam-105b-text/1",
                               prompt_version="taffybop-extract/2", max_input_chars=12000, max_output_tokens=2048))


class FlowError(RuntimeError):
    """Public-safe error; never include a connection string or credential."""


class Account(Contract):
    observed_at: AwareDatetime
    credential_sha256: Digest
    account_reference: Reference
    observation_reference: Reference
    no_payment_method: Literal[True]
    automatic_recharge_disabled: Literal[True]
    balance: Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9]+(?:\.[0-9]+)?$")]


class LlamaAccount(Account):
    pause_on_exhaustion: Literal[True]
    active_jobs: Literal[0]
    key_binding_http_status: Literal[200]
    organization_id: Reference
    project_id: Reference


class SarvamAccount(Account):
    funding_observation: Literal["promotional_prepaid_access"]
    balance_unit: Literal["Sarvam API credits"]


class Scope(Contract):
    scope_id: UUID
    owner_key: Owner
    created_at: AwareDatetime
    expires_at: AwareDatetime
    hosted_env_sha256: Digest
    qualification_sha256: Digest
    tls_scope_sha256: Digest
    operator_review_complete: Literal[True]
    new_finite_request: Literal[True]
    user_accepted_estimate_overshoot: Literal[True]
    paid_purchase_limit: Literal["0"]
    source_sha256: Literal[SOURCE_SHA256] = SOURCE_SHA256
    source_size_bytes: Literal[SOURCE_SIZE] = SOURCE_SIZE
    schema_sha256: Literal[SCHEMA_SHA256] = SCHEMA_SHA256
    max_r2_requests: Literal[200] = 200
    max_r2_authored_bytes: Literal[20971520] = 20971520
    max_mutation_requests: Literal[12] = 12
    llamacloud: LlamaAccount
    sarvam: SarvamAccount

    @model_validator(mode="after")
    def finite(self):
        if (not timedelta(0) < self.expires_at - self.created_at <= timedelta(minutes=60)
                or any(not timedelta(0) <= self.created_at - account.observed_at < timedelta(minutes=60)
                       or self.expires_at > account.observed_at + timedelta(minutes=60)
                       for account in (self.llamacloud, self.sarvam))
                or Decimal(self.llamacloud.balance) < 3 or Decimal(self.sarvam.balance) <= 0):
            raise ValueError("A new finite scope requires recent funded account observations")
        return self


@contextmanager
def locked(path: Path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.getuid():
            raise FlowError("Unsafe local lock")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


class Journal:
    """Exclusive, fsynced records; uncertain attempts stay consumed."""

    def __init__(self, root: Path, binding: str):
        self.root, self.binding = root, binding
        if not root.is_absolute() or root.is_symlink() or not root.is_dir():
            raise FlowError("Use an existing private absolute scope directory")
        info = root.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise FlowError("Scope directory must be owner-private")

    def read(self, name):
        return json.loads(hosted._private_bytes(self.root / (name + ".json")))

    def write(self, name, value):
        path = self.root / (name + ".json")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(canonical(value))
            stream.flush()
            os.fsync(stream.fileno())
        directory = os.open(self.root, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def exists(self, name):
        return (self.root / (name + ".json")).exists()

    def reserve(self, category, maximum, *, amount=0, byte_limit=None):
        with locked(self.root / (category + ".lock")):
            records = sorted(self.root.glob(category + "-*.json"))
            used_bytes = 0
            for index, path in enumerate(records):
                entry = json.loads(hosted._private_bytes(path))
                if path.name != f"{category}-{index:04d}.json" or entry.get("binding") != self.binding:
                    raise FlowError("Durable request journal changed")
                used_bytes += entry["bytes"]
            if len(records) >= maximum or byte_limit is not None and used_bytes + amount > byte_limit:
                raise FlowError("Finite request budget is consumed")
            self.write(f"{category}-{len(records):04d}", {"binding": self.binding, "bytes": amount,
                                                      "reserved_at": now().isoformat()})


class BudgetedClient:
    """Count each SDK method before dispatch, including reads and failures."""
    METHODS = {"head_bucket", "head_object", "get_object", "put_object", "delete_object", "list_objects_v2"}

    def __init__(self, client, journal, scope):
        self.client, self.journal, self.scope = client, journal, scope

    def __getattr__(self, name):
        if name not in self.METHODS:
            raise FlowError("Object operation is outside this finite flow")
        def call(**kwargs):
            size = len(kwargs["Body"]) if name == "put_object" else 0
            self.journal.reserve("r2", self.scope.max_r2_requests, amount=size,
                                 byte_limit=self.scope.max_r2_authored_bytes)
            return getattr(self.client, name)(**kwargs)
        return call


def install_object_budget(journal, scope):
    from app.product import r2_storage
    original = r2_storage.R2ArtifactStore
    if getattr(original, "_finite_binding", None) is not None:
        if original._finite_binding != journal.binding:
            raise FlowError("A process cannot switch finite object scopes")
        return
    class ScopedR2(original):
        _finite_binding = journal.binding
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._client = BudgetedClient(self._client, journal, scope)
    r2_storage.R2ArtifactStore = ScopedR2


class Flow:
    def __init__(self, scope_file: Path, env_file: Path, qualification: Path):
        self.scope_file, self.env_file, self.qualification = scope_file, env_file, qualification
        raw = hosted._private_bytes(scope_file)
        self.scope = Scope.model_validate_json(raw)
        self.journal = Journal(scope_file.parent, digest(raw))
        self.values = hosted.load_configuration(env_file)
        hosted.require_qualification(qualification, self.values)
        if (digest(hosted._private_bytes(env_file)) != self.scope.hosted_env_sha256
                or digest(hosted._private_bytes(qualification)) != self.scope.qualification_sha256
                or digest(hosted._private_bytes(hosted.TLS_GATE.parent / "scope.json")) != self.scope.tls_scope_sha256):
            raise FlowError("Exact hosted configuration, qualification or approved TLS changed")

    def active(self, *, allow_expired=False):
        if (digest(hosted._private_bytes(self.scope_file)) != self.journal.binding
                or self.scope.created_at > now()
                or not allow_expired and (now() >= self.scope.expires_at or self.journal.exists("halted"))):
            raise FlowError("Finite processing window is invalid or closed")

    def halt(self, reason):
        """A provider failure cannot be cleared by restarting the process."""
        with locked(self.journal.root / "halt.lock"):
            if not self.journal.exists("halted"):
                self.journal.write("halted", {"binding": self.journal.binding, "reason": reason,
                                               "halted_at": now().isoformat()})

    def database(self):
        return Database.from_env(self.values)

    def install(self, *, worker=False):
        hosted.install_environment(self.values)
        if worker:
            os.environ["TAFFYBOP_RUNTIME_PROFILE"] = "product_worker_local"
        install_object_budget(self.journal, self.scope)

    def rows(self, table):
        if table not in {"documents", "jobs", "extractions", "template_versions"}:
            raise FlowError("Unknown flow table")
        from psycopg import sql
        with self.database().connect() as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            return conn.execute(sql.SQL("SELECT * FROM product.{} WHERE owner_key=%s").format(sql.Identifier(table)),
                                (self.scope.owner_key,)).fetchall()

    def snapshot(self):
        return {name: len(self.rows(name)) for name in ("documents", "jobs", "extractions", "template_versions")}

    def prepare(self):
        """Explicit one-time test allowance; no provider authority or dispatch."""
        from app.product.quotas import QuotaPlan, register_plan, assign_plan
        from app.product.retention import ResourcePolicy, register_resource_policy, assign_resource_policy
        self.active()
        if self.journal.exists("prepared"):
            if self.journal.read("prepared")["binding"] != self.journal.binding:
                raise FlowError("Prepared scope changed")
            return {"already_prepared": True, "replenished": False}
        baseline = self.snapshot()
        if any(baseline.values()):
            raise FlowError("The exact approved owner must have an empty workspace")
        db = self.database()
        with db.connect() as conn:
            profile = conn.execute("SELECT email_verified FROM product.identity_profiles WHERE owner_key=%s",
                                   (self.scope.owner_key,)).fetchone()
            grants = conn.execute("SELECT count(*) AS n FROM product.owner_quota_plans WHERE owner_key=%s",
                                  (self.scope.owner_key,)).fetchone()
            if not profile or profile["email_verified"] is not True or grants["n"]:
                raise FlowError("Expected verified owner with no previous allowance")
        self.journal.write("prepare-attempt", {"binding": self.journal.binding, "baseline": baseline})
        name = "hosted-e2e-" + str(self.scope.scope_id)
        quota = QuotaPlan(plan_id=name, version=1, credit_limit="2", period="nonrenewing",
                          rule_version="test-units-not-provider-money/v1", credits_per_page={"cost_effective": "1"},
                          extraction_credits_per_run="1", max_pending_jobs=1, max_admissions_per_minute=2,
                          max_pages_per_document=1)
        register_plan(db, quota)
        assign_plan(db, self.scope.owner_key, name, 1)
        policy = ResourcePolicy(policy_id=name, version=1, max_storage_bytes=20971520, max_templates=1, retention_days=7)
        register_resource_policy(db, policy)
        assign_resource_policy(db, self.scope.owner_key, name, 1)
        self.journal.write("prepared", {"binding": self.journal.binding, "baseline": baseline})
        return {"prepared": True, "provider_authorities": 0, "internal_units": 2}

    def ready(self, *, allow_expired=False):
        self.active(allow_expired=allow_expired)
        if self.journal.read("prepared")["binding"] != self.journal.binding:
            raise FlowError("An explicitly prepared workspace is required")

    def source(self):
        self.ready()
        with self.database().connect() as conn:
            rows = conn.execute("SELECT d.id,d.owner_key,d.page_count,d.state,d.source_artifact_id,"
                                "a.sha256,a.media_type,a.size_bytes FROM product.documents d JOIN product.artifacts a "
                                "ON a.id=d.source_artifact_id WHERE d.owner_key=%s", (self.scope.owner_key,)).fetchall()
        if len(rows) != 1:
            raise FlowError("Exactly one approved source is required")
        row = rows[0]
        if (row["state"] != "active" or row["page_count"] != 1 or row["media_type"] != "application/pdf"
                or row["sha256"] != self.scope.source_sha256 or row["size_bytes"] != self.scope.source_size_bytes):
            raise FlowError("Saved source differs from the approved one-page fixture")
        return {"document_id": str(row["id"]), "source_artifact_id": str(row["source_artifact_id"]),
                "source_sha256": row["sha256"]}

    def exact_job(self):
        source, rows = self.source(), self.rows("jobs")
        if len(rows) != 1:
            raise FlowError("Exactly one parse is required")
        row = rows[0]
        if (str(row["document_id"]) != source["document_id"]
                or row["payload"]["settings"] != settings()[0].model_dump(mode="json")
                or row["payload"]["status"] in {"failed", "submission_unknown", "cancelled", "cancel_requested"}):
            raise FlowError("Parse mismatch or uncertain outcome; no retry")
        return row

    def exact_run(self):
        from app.product.templates import TemplateRepository
        job, runs = self.exact_job(), self.rows("extractions")
        actual = job["payload"].get("usage", {}).get("actual_credits")
        if (job["payload"]["status"] != "succeeded" or actual is None or not Decimal(0) <= Decimal(actual) <= 3
                or len(runs) != 1):
            raise FlowError("One extraction requires a successful parse with known bounded usage")
        run = runs[0]["payload"]
        with self.database().connect() as conn:
            version = conn.execute("SELECT * FROM product.template_versions WHERE id=%s AND owner_key=%s",
                                   (run["template_version_id"], self.scope.owner_key)).fetchone()
            schema = TemplateRepository.schema_for_version(conn, version["id"]) if version else None
        if (not version or digest(canonical(schema)) != self.scope.schema_sha256
                or str(run["document_id"]) != str(job["document_id"])
                or str(run["parse_result_id"]) != str(job["payload"]["result_id"])
                or run["settings"] != settings()[1].model_dump(mode="json")
                or str(version["template_id"]) != str(run["template_id"])
                or version["version"] != run["template_version"]
                or run["status"] in {"failed", "submission_unknown", "extracting"}):
            raise FlowError("Extraction source, schema or settings differ; no retry")
        return run, schema

    def request_binding(self, run, schema):
        import httpx
        from app.product.contracts import ParseResult
        from app.product.sarvam_extraction import _protocol, build_request, TOKEN_FRAMING_GUARD
        with self.database().connect() as conn:
            row = conn.execute("SELECT payload FROM product.parse_results WHERE id=%s AND owner_key=%s",
                               (run["parse_result_id"], self.scope.owner_key)).fetchone()
        parsed = ParseResult.model_validate(row["payload"])
        if str(parsed.id) != str(run["parse_result_id"]) or parsed.raw.sha256 != run["parse_sha256"]:
            raise FlowError("Saved parse identity changed")
        wire = httpx.Request("POST", _protocol(settings()[1])[0] + "/chat/completions",
                             json=build_request(parsed, schema, settings()[1])).content
        if len(wire) + TOKEN_FRAMING_GUARD > 16384:
            raise FlowError("Exact request exceeds the finite input bound; no truncation")
        return {"run_id": str(run["id"]), "parse_result_id": str(run["parse_result_id"]),
                "parse_sha256": run["parse_sha256"], "source_sha256": self.scope.source_sha256,
                "template_version_id": str(run["template_version_id"]), "schema_sha256": digest(canonical(schema)),
                "request_sha256": digest(wire)}

    def key(self, provider, key_file):
        values = dotenv_values(stream=StringIO(hosted._private_bytes(key_file).decode()), interpolate=False)
        if set(values) != {"LLAMA_CLOUD_API_KEY", "TAFFYBOP_SARVAM_API_KEY"}:
            raise FlowError("Use the dedicated two-provider private key file")
        name = "LLAMA_CLOUD_API_KEY" if provider == "llamacloud" else "TAFFYBOP_SARVAM_API_KEY"
        key = values[name]
        if (not isinstance(key, str) or not key or len(key) > 4096 or any(char.isspace() for char in key)
                or digest(key.encode()) != getattr(self.scope, provider).credential_sha256):
            raise FlowError("Provider key differs from current reviewed account evidence")
        return key

    def register_parse(self, key_file):
        from app.product.parse_qualification import (OnePdfFreeCreditParseQualificationAuthorization,
            ONE_PDF_FREE_CREDIT_POLICY, ONE_PDF_FREE_CREDIT_ATTESTATION, register_parse_qualification)
        self.ready()
        account, job = self.scope.llamacloud, self.exact_job()
        self.key("llamacloud", key_file)
        if job["payload"]["status"] != "queued":
            raise FlowError("Only the exact new queued parse may be registered")
        evidence = canonical({"scope": self.scope.model_dump(mode="json"), "job_id": str(job["id"]), "source": self.source()})
        account_raw = canonical(account.model_dump(mode="json"))
        value = OnePdfFreeCreditParseQualificationAuthorization(id=uuid4(), policy=ONE_PDF_FREE_CREDIT_POLICY,
            owner_key=self.scope.owner_key, source_sha256=self.scope.source_sha256,
            account_reference=account.account_reference, credential_sha256=account.credential_sha256,
            job_ids=(job["id"],), settings=settings()[0], max_jobs=1, max_pages=1,
            credit_ceiling="3", usage_value_ceiling_usd="0.0045", paid_charge_ceiling_usd="0",
            per_job_credit_reservation="3", per_job_usage_value_reservation_usd="0.0045", per_job_paid_charge_reservation_usd="0",
            approved_at=now(), expires_at=self.scope.expires_at, authorization_reference="hosted-e2e-" + str(self.scope.scope_id),
            authorization_evidence_sha256=digest(evidence), operator_reference="root-reviewed-hosted-e2e",
            account_observed_at=account.observed_at, initial_free_credit_balance=account.balance,
            free_or_prepaid_account_verified=True, no_payment_method_verified=True, auto_reload_disabled_verified=True,
            pause_on_exhaustion_verified=True, user_accepted_estimate_overshoot=True,
            account_condition_reference=account.observation_reference, account_condition_evidence_sha256=digest(account_raw),
            recorded_operator_attestation=ONE_PDF_FREE_CREDIT_ATTESTATION)
        self.journal.write("parse-registration-attempt", value.model_dump(mode="json"))
        self.journal.write("parse-approval-evidence", json.loads(evidence))
        self.journal.write("parse-account-evidence", json.loads(account_raw))
        register_parse_qualification(self.database(), value, authorization_evidence=evidence, account_evidence=account_raw)
        self.journal.write("parse-authority", value.model_dump(mode="json"))
        return {"registered_parse_jobs": 1, "provider_calls": 0}

    def parse_step(self, key_file):
        from app.product.parse_qualification import qualification_from_json
        from app.product.worker import run_qualified
        self.ready()
        job, key = self.exact_job(), self.key("llamacloud", key_file)
        value = qualification_from_json(hosted._private_bytes(self.journal.root / "parse-authority.json"))
        if (value.owner_key != self.scope.owner_key or tuple(map(str, value.job_ids)) != (str(job["id"]),)
                or value.source_sha256 != self.scope.source_sha256 or value.expires_at != self.scope.expires_at
                or job["payload"]["status"] == "succeeded" or self.rows("extractions")):
            raise FlowError("Parse is consumed or differs from its exact authority")
        self.install(worker=True)
        self.journal.reserve("parse-step", 120)
        try:
            result = asyncio.run(run_qualified(self.database(), Path(self.values["TAFFYBOP_ARTIFACT_ROOT"]),
                Path(self.values["TAFFYBOP_DELETION_LEDGER_ROOT"]), value, steps=1, key_provider=lambda: key))
            if set(result.get("outcomes", {})) - {"accepted", "running", "idle", "succeeded"}:
                raise FlowError("Parse failed or became uncertain; inspect without retry")
        except Exception:
            self.halt("parse_step_failed_or_uncertain")
            raise
        return result

    def register_extract(self, key_file):
        from app.product.extraction_allowance import ExtractionAllowance, register_extraction_allowance
        from app.product.extraction_qualification import ExtractionTransportAuthorization, register_extraction_transport
        from app.product.extraction_provider_budget import (ExtractionProviderAccountEvidence,
            ExtractionProviderBudgetPolicy, register_extraction_provider_budget)
        from app.product.sarvam_extraction import _protocol
        self.ready()
        self.key("sarvam", key_file)
        run, schema = self.exact_run()
        if run["status"] != "queued":
            raise FlowError("Only the exact queued extraction may be registered")
        account, binding = self.scope.sarvam, self.request_binding(run, schema)
        allowance = ExtractionAllowance(id=uuid4(), run_ids=(run["id"],), settings=settings()[1], max_attempts=1,
                                       max_input_chars=12000, max_output_tokens=2048, expires_at=self.scope.expires_at)
        evidence = canonical({"scope": self.scope.model_dump(mode="json"), "binding": binding})
        authority = ExtractionTransportAuthorization(id=uuid4(), allowance_id=allowance.id, owner_key=self.scope.owner_key,
            settings=settings()[1], endpoint_kind="remote_https", base_url=_protocol(settings()[1])[0],
            credential_sha256=account.credential_sha256, approved_at=now(), expires_at=self.scope.expires_at,
            authorization_reference="hosted-e2e-" + str(self.scope.scope_id), authorization_evidence_sha256=digest(evidence))
        observation_raw = canonical(account.model_dump(mode="json"))
        observed = ExtractionProviderAccountEvidence(evidence_kind="live_account_observation", account_reference=account.account_reference,
            credential_sha256=account.credential_sha256, observed_at=account.observed_at, valid_until=self.scope.expires_at,
            source_reference=account.observation_reference, source_observation_sha256=digest(observation_raw),
            funding_observation=account.funding_observation, observed_balance=account.balance, observed_balance_unit=account.balance_unit,
            observed_promotional_balance_inr=None, saved_payment_method_present=False, automatic_recharge_enabled=False)
        account_raw = canonical(observed.model_dump(mode="json"))
        budget = ExtractionProviderBudgetPolicy(authorization_id=authority.id, account_reference=account.account_reference,
            account_evidence_sha256=digest(account_raw), credential_sha256=account.credential_sha256,
            settings=settings()[1], run_ids=allowance.run_ids, max_calls=1, max_input_tokens_per_call=16384,
            max_output_tokens_per_call=2048, total_estimated_cost_inr="2", expires_at=self.scope.expires_at)
        self.journal.write("extraction-registration-attempt", {"binding": binding, "allowance": allowance.model_dump(mode="json"),
                            "authority": authority.model_dump(mode="json"), "budget": budget.model_dump(mode="json")})
        self.journal.write("extraction-approval-evidence", json.loads(evidence))
        self.journal.write("sarvam-observation", json.loads(observation_raw))
        self.journal.write("sarvam-account-evidence", json.loads(account_raw))
        register_extraction_allowance(self.database(), allowance)
        register_extraction_transport(self.database(), authority, authorization_evidence=evidence)
        register_extraction_provider_budget(self.database(), authority, budget, account_evidence=account_raw, account_observation=observation_raw)
        self.journal.write("extraction-authority", authority.model_dump(mode="json"))
        return {"registered_extraction_calls": 1, "provider_calls": 0}

    def extract_one(self, key_file):
        from app.product.extraction_qualification import ExtractionTransportAuthorization, run_qualified_extraction
        self.ready()
        run, schema = self.exact_run()
        key = self.key("sarvam", key_file)
        value = ExtractionTransportAuthorization.model_validate(self.journal.read("extraction-authority"))
        pending = self.journal.read("extraction-registration-attempt")
        if (run["status"] != "queued" or pending["binding"] != self.request_binding(run, schema)
                or pending["allowance"]["run_ids"] != [str(run["id"])]
                or value.owner_key != self.scope.owner_key or value.expires_at != self.scope.expires_at):
            raise FlowError("Extraction is consumed or differs from its immutable request")
        self.journal.write("extraction-execution-attempt", {"binding": pending["binding"], "started_at": now().isoformat()})
        self.install(worker=True)
        try:
            result = asyncio.run(run_qualified_extraction(self.database(), Path(self.values["TAFFYBOP_ARTIFACT_ROOT"]),
                Path(self.values["TAFFYBOP_DELETION_LEDGER_ROOT"]), value,
                environ={"TAFFYBOP_EXTRACTION_MODEL": value.settings.model, "TAFFYBOP_EXTRACTION_BASE_URL": value.base_url,
                         "TAFFYBOP_EXTRACTION_ENDPOINT_KIND": "remote_https", "TAFFYBOP_SARVAM_API_KEY": key}))
            if result is None or result.status not in {"succeeded", "needs_review"}:
                raise FlowError("Extraction did not complete; inspect without retry")
        except Exception:
            self.halt("extraction_failed_or_uncertain")
            raise
        return {"run": None if result is None else {"id": str(result.id), "status": result.status,
                                                   "usage": result.usage.model_dump(mode="json")}}

    def application(self):
        from app.product.api import ParseAdmission
        from app.product.extraction_admission import ExtractionAdmission, ExtractionSourceClassification
        self.ready(allow_expired=True)
        self.install()
        from app.product.server import create_product_app
        app = create_product_app(
            parse_admission=ParseAdmission(owners=frozenset({self.scope.owner_key}), settings=(settings()[0],), expires_at=self.scope.expires_at),
            extraction_admission=ExtractionAdmission(owners=frozenset({self.scope.owner_key}), settings=(settings()[1],),
                expires_at=self.scope.expires_at, sources=(ExtractionSourceClassification(
                    source_sha256=self.scope.source_sha256, classification="simple", visual_required=False),)))
        service = app.state.product_api_service
        if service is None:
            raise FlowError("Hosted product API was not configured")
        app.state.product_api_service = replace(service, repository=BoundedRepository(service.repository, self))
        return FiniteBoundary(app, self)

    def serve(self):
        gate = hosted._tls_gate()
        cert, key, deadline = gate.check_tls()
        if self.scope.expires_at > deadline:
            raise FlowError("Processing scope exceeds approved HTTPS lifetime")
        asyncio.run(hosted._run_server(gate.DeadlineBoundary(self.application(), deadline), cert, key, deadline))


class BoundedRepository:
    def __init__(self, inner, flow):
        self.inner, self.flow = inner, flow

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def create_document(self, owner, **kwargs):
        from app.product.quotas import QuotaError
        self.flow.ready()
        if (owner != self.flow.scope.owner_key or kwargs["media_type"] != "application/pdf" or kwargs["page_count"] != 1
                or len(kwargs["data"]) != self.flow.scope.source_size_bytes
                or digest(kwargs["data"]) != self.flow.scope.source_sha256):
            raise QuotaError("test_upload_scope", "This validation permits only its prepared one-page invoice.")
        with locked(self.flow.journal.root / "intake.lock"):
            if self.flow.rows("documents"):
                raise QuotaError("test_document_limit", "The one document slot is already used.")
            self.flow.journal.write("upload-attempt", {"binding": self.flow.journal.binding})
            return self.inner.create_document(owner, **kwargs)

    def enqueue_parse(self, owner, document_id, *, idempotency_key, settings, **kwargs):
        from app.product.quotas import QuotaError
        self.flow.ready()
        if owner != self.flow.scope.owner_key or settings != globals()["settings"]()[0]:
            raise QuotaError("test_parse_scope", "Only this validation's one-page parse is enabled.")
        with locked(self.flow.journal.root / "intake.lock"):
            source, existing = self.flow.source(), self.flow.rows("jobs")
            if str(document_id) != source["document_id"] or existing and (
                    len(existing) != 1 or existing[0]["idempotency_key"] != idempotency_key):
                raise QuotaError("test_parse_limit", "The one parse request is already used.")
            return self.inner.enqueue_parse(owner, document_id, idempotency_key=idempotency_key, settings=settings, **kwargs)


class FiniteBoundary:
    MUTATIONS = re.compile(r"^/v2/(?:documents(?:/[0-9a-f-]+/parse)?|templates(?:/[0-9a-f-]+/versions)?|extractions(?:/[0-9a-f-]+/reviews)?)$")

    def __init__(self, app, flow):
        self.app, self.flow, self.lock = app, flow, asyncio.Lock()

    async def __call__(self, scope, receive, send):
        from starlette.responses import JSONResponse
        path, method = scope.get("path", ""), scope.get("method", "GET")
        if scope["type"] != "http" or not path.startswith("/v2/") or method in {"GET", "HEAD", "OPTIONS"}:
            return await self.app(scope, receive, send)
        async with self.lock:
            try:
                self.flow.ready()
                if method != "POST" or not self.MUTATIONS.fullmatch(path):
                    raise FlowError("This change is outside the finite validation flow")
                if path == "/v2/extractions":
                    existing = self.flow.rows("extractions")
                    keys = [value.decode("latin1") for name, value in scope.get("headers", []) if name.lower() == b"idempotency-key"]
                    if existing and (len(existing) != 1 or len(keys) != 1 or existing[0]["idempotency_key"] != keys[0]):
                        raise FlowError("The one extraction slot is already used")
                self.flow.journal.reserve("mutation", self.flow.scope.max_mutation_requests)
            except (FlowError, OSError, ValueError):
                return await JSONResponse({"error": {"code": "finite_validation_scope",
                    "message": "This finite validation change is unavailable. Saved results and sign-in/sign-out remain available."}},
                    status_code=403, headers={"Cache-Control": "no-store"})(scope, receive, send)
            return await self.app(scope, receive, send)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "prepare", "snapshot", "serve", "register-parse", "parse-step", "register-extract", "extract-one", "watch"))
    parser.add_argument("--scope", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--qualification", type=Path, required=True)
    parser.add_argument("--keys", type=Path)
    args = parser.parse_args()
    try:
        flow = Flow(args.scope, args.env_file, args.qualification)
        if args.command in {"register-parse", "parse-step", "register-extract", "extract-one", "watch"} and args.keys is None:
            raise FlowError("A separate private provider key file is required")
        if args.command == "check":
            result = {"offline_configuration_valid": True, "provider_calls": 0}
        elif args.command == "serve":
            flow.serve()
            return
        elif args.command == "watch":
            with locked(flow.journal.root / "watch.lock"):
                while True:
                    flow.ready()
                    jobs, runs = flow.rows("jobs"), flow.rows("extractions")
                    if jobs:
                        job = flow.exact_job()
                        if job["payload"]["status"] != "succeeded":
                            if not flow.journal.exists("parse-authority"):
                                flow.register_parse(args.keys)
                            result = flow.parse_step(args.keys)
                            print(json.dumps(result, default=str), flush=True)
                        elif runs:
                            run, _ = flow.exact_run()
                            if run["status"] in {"succeeded", "needs_review"}:
                                result = {"complete": True, "parse_jobs": 1, "extraction_calls": 1}
                                break
                            if not flow.journal.exists("extraction-authority"):
                                flow.register_extract(args.keys)
                            result = flow.extract_one(args.keys)
                            print(json.dumps(result, default=str), flush=True)
                    time.sleep(5)
        elif args.command in {"prepare", "snapshot"}:
            result = getattr(flow, args.command)()
        else:
            result = getattr(flow, args.command.replace("-", "_"))(args.keys)
        print(json.dumps(result, default=str))
    except Exception:
        parser.exit(1, "Finite hosted flow stopped; inspect the private journal and exact saved state before any further action.\n")


if __name__ == "__main__":
    main()
