"""Persistent, wake-driven processing under registered free-account policies.

User actions enqueue ordinary jobs. This coordinator derives exact immutable
job authorities; it never renews historical scopes, credentials, or account
observations. An idle process checks a local wake file, allowing Neon to sleep.
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import time
from typing import Annotated
from uuid import UUID, uuid5

import httpx
from pydantic import Field, model_validator
from psycopg.types.json import Jsonb

from app.product.contracts import Contract, Job, ParseResult
from app.product.database import MigrationError
from app.product.extraction_models import ExtractionRun
from app.product.operational_policy import get_operational_policy, OperationalPolicyError, settle_operational_dispatch

NAMESPACE = UUID("0d93ef8c-9604-4542-8426-f6e24ae8effb")
MAX_INPUT_CHARS = 24000
MAX_INPUT_TOKENS = 32768
MAX_OUTPUT_TOKENS = 4096


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def fingerprint(value):
    return sha256(canonical(value)).hexdigest()


def private_bytes(path, maximum=2*1024*1024):
    path = Path(path)
    with path.open("rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Worker evidence must remain private")
        data = handle.read(maximum+1)
    if not data or len(data) > maximum:
        raise ValueError("Worker evidence is missing or exceeds its bound")
    return data


class OperationalWorkerConfig(Contract):
    llama_policy_id: UUID
    sarvam_policy_id: UUID
    account_evidence_paths: dict[str, Path]
    wake_path: Path
    poll_seconds: Annotated[float, Field(ge=1, le=30)] = 5
    recovery_seconds: Annotated[float, Field(ge=600, le=3600)] = 600

    @model_validator(mode="after")
    def paths(self):
        if set(self.account_evidence_paths) != {"llamaparse", "sarvam"}:
            raise ValueError("Both original account evidence files are required")
        for path in (*self.account_evidence_paths.values(), self.wake_path):
            if not path.is_absolute() or ".." in path.parts:
                raise ValueError("Worker paths must be absolute")
        return self


class _StandingOperations:
    """Shared policy checks and exact one-use authorities for both coordinators."""

    def _account_evidence(self, provider):
        raise NotImplementedError

    def _policy(self, conn, provider, *, active=True):
        key_name = "LLAMA_CLOUD_API_KEY" if provider == "llamaparse" else "TAFFYBOP_SARVAM_API_KEY"
        key = self.environ.get(key_name, "").strip()
        if not key:
            raise OperationalPolicyError("operational_policy_missing")
        policy_id = self.config.llama_policy_id if provider == "llamaparse" else self.config.sarvam_policy_id
        transport = self.parse_transport if provider == "llamaparse" else self.extraction_transport
        return get_operational_policy(conn, policy_id, provider=provider, credential_sha256=sha256(key.encode()).hexdigest(),
            synthetic_for_mock=isinstance(transport, httpx.MockTransport), require_active=active)

    def _check_policies(self):
        with self.database.connect() as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            for provider in ("llamaparse", "sarvam"):
                policy = self._policy(conn, provider, active=False)
                if sha256(self._account_evidence(provider)).hexdigest() != policy.account_evidence_sha256:
                    raise OperationalPolicyError()
        return {"configured": True, "provider_calls": 0}

    def _parse_candidate(self, target_id: UUID | None = None):
        with self.database.connect() as conn:
            # Existing capacity must be reconciled using its own immutable authority.
            active = conn.execute("""SELECT j.*,q.payload AS authority FROM product.worker_executions e
                JOIN product.jobs j ON j.id=e.job_id LEFT JOIN product.parse_qualification_reservations r ON r.job_id=j.id
                LEFT JOIN product.parse_qualifications q ON q.id=r.qualification_id WHERE e.capacity_slot=1""").fetchone()
            if active:
                if target_id is not None and active["id"] != target_id:
                    return None
                authority = active["authority"] or {}
                if authority.get("operational_policy_id") != str(self.config.llama_policy_id):
                    return None
                return active
            return conn.execute("""SELECT j.*,a.sha256 AS source_sha256,q.payload AS authority FROM product.jobs j
                JOIN product.documents d ON (d.owner_key,d.id)=(j.owner_key,j.document_id)
                JOIN product.artifacts a ON (a.owner_key,a.id)=(d.owner_key,d.source_artifact_id)
                LEFT JOIN product.parse_qualifications q ON q.payload->'job_ids' @> jsonb_build_array(j.id::text)
                WHERE j.payload->>'status'='queued' AND d.state='active'
                AND (d.expires_at IS NULL OR d.expires_at>clock_timestamp())
                AND j.payload->'settings'->>'mode'='cost_effective'
                AND j.payload->'settings'->>'requested_version'='2026-09-28'
                AND (q.id IS NULL OR q.payload->>'operational_policy_id'=%s)
                AND (j.payload->>'created_at')::timestamptz >= (SELECT (payload->>'approved_at')::timestamptz
                    FROM product.operational_provider_policies WHERE id=%s)
                AND (%s::uuid IS NULL OR j.id=%s)
                AND EXISTS(SELECT 1 FROM product.quota_reservations c WHERE c.job_id=j.id)
                ORDER BY coalesce((SELECT max(e.admitted_at) FROM product.worker_executions e JOIN product.jobs old
                  ON old.id=e.job_id WHERE old.owner_key=j.owner_key),'-infinity'::timestamptz),
                  j.payload->>'created_at',j.id LIMIT 1""", (str(self.config.llama_policy_id), self.config.llama_policy_id, target_id, target_id)).fetchone()

    def _register_parse(self, row):
        from app.product.parse_qualification import (qualification_from_json, StandingFreeCreditParseAuthorization,
            STANDING_FREE_CREDIT_POLICY, STANDING_FREE_CREDIT_ATTESTATION, register_parse_qualification)
        from app.product.provider_config import estimate_base_credits
        if row.get("authority"):
            return qualification_from_json(json.dumps(row["authority"]))
        job = Job.model_validate(row["payload"])
        with self.database.connect() as conn:
            policy = self._policy(conn, "llamaparse")
        observed = self._account_evidence("llamaparse")
        if job.created_at < policy.approved_at:
            raise OperationalPolicyError("operational_legacy_queue")
        approved = job.created_at
        expires = min(approved+timedelta(days=7), policy.valid_until)
        binding = {"policy": policy.model_dump(mode="json"), "job_id": str(job.id), "owner_key": row["owner_key"],
                   "source_sha256": row["source_sha256"], "settings": job.settings.model_dump(mode="json"),
                   "disable_cache": True}
        evidence = canonical(binding)
        credits = estimate_base_credits(job.settings, job.settings.max_pages)
        value = StandingFreeCreditParseAuthorization(id=uuid5(policy.id, "parse:"+str(job.id)),
            policy=STANDING_FREE_CREDIT_POLICY, operational_policy_id=policy.id,
            owner_key=row["owner_key"], account_reference=policy.account_reference, credential_sha256=policy.credential_sha256,
            job_ids=(job.id,), settings=job.settings, max_jobs=1, max_pages=job.settings.max_pages,
            credit_ceiling=credits, per_job_credit_reservation=credits,
            usage_value_ceiling_usd=credits*Decimal("0.0015"), per_job_usage_value_reservation_usd=credits*Decimal("0.0015"),
            paid_charge_ceiling_usd="0", per_job_paid_charge_reservation_usd="0", approved_at=approved, expires_at=expires,
            authorization_reference="operational-parse-"+str(job.id), authorization_evidence_sha256=sha256(evidence).hexdigest(),
            operator_reference="standing-policy-coordinator", source_sha256=row["source_sha256"],
            account_observed_at=policy.observed_at, account_condition_reference=policy.authorization_reference[:200],
            account_condition_evidence_sha256=policy.account_evidence_sha256,
            recorded_operator_attestation=STANDING_FREE_CREDIT_ATTESTATION, disable_cache=True)
        register_parse_qualification(self.database, value, authorization_evidence=evidence, account_evidence=observed)
        return value

    def _settle_parses(self, target_id: UUID | None = None):
        with self.database.connect() as conn:
            rows = conn.execute("""SELECT j.id,j.payload FROM product.operational_provider_reservations r
                JOIN product.jobs j ON j.id=r.operation_id LEFT JOIN product.operational_provider_outcomes o ON o.operation_id=j.id
                WHERE r.policy_id=%s AND o.operation_id IS NULL
                AND (%s::uuid IS NULL OR j.id=%s)
                AND j.payload->>'status' IN ('succeeded','failed','cancelled','submission_unknown')""",
                (self.config.llama_policy_id, target_id, target_id)).fetchall()
            for row in rows:
                job = row["payload"]
                actual = (job.get("usage") or {}).get("actual_credits")
                state = "succeeded" if job["status"] == "succeeded" else "failed"
                reason = None
                if actual is None:
                    state, reason = "unknown", "provider_usage_unknown"
                if job["status"] == "submission_unknown":
                    state, reason = "unknown", "provider_dispatch_unknown"
                settle_operational_dispatch(conn, self.config.llama_policy_id, row["id"], status=state,
                    actual_amount=actual, reason=reason)

    def _settle_extractions(self, target_id: UUID | None = None):
        """Recover persisted terminal usage and expired claims without another POST."""
        from app.product.extraction_qualification import ExtractionTransportAuthorization
        from app.product.extraction_provider_budget import settle_provider_budget
        from app.product.operational_policy import halt_operational_policy
        with self.database.connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(729041,103)")
            conn.execute("SELECT pg_advisory_xact_lock(729041,107)")
            rows = conn.execute("""SELECT e.id,e.payload,e.lease_until,t.payload AS authority,
                    clock_timestamp() AS current_time
                FROM product.extraction_provider_budgets b JOIN product.extraction_transport_authorizations t ON t.id=b.authorization_id
                JOIN product.extraction_allowances a ON a.id=t.allowance_id
                JOIN product.extractions e ON a.payload->'run_ids' @> jsonb_build_array(e.id::text)
                LEFT JOIN product.operational_provider_outcomes o ON o.operation_id=e.id
                WHERE b.account_evidence->>'operational_policy_id'=%s AND o.operation_id IS NULL
                  AND (%s::uuid IS NULL OR e.id=%s)
                  AND e.payload->>'status'<>'queued' FOR UPDATE OF e""", (str(self.config.sarvam_policy_id), target_id, target_id)).fetchall()
            for row in rows:
                if (row["payload"]["status"] == "extracting" and row["lease_until"] is not None
                        and row["lease_until"] <= row["current_time"]):
                    run = ExtractionRun.model_validate({**row["payload"], "status": "submission_unknown",
                        "issues": ["worker_lease_expired"], "updated_at": row["current_time"]})
                    conn.execute("UPDATE product.extractions SET payload=%s WHERE id=%s", (Jsonb(run.model_dump(mode="json")), row["id"]))
                    halt_operational_policy(conn, self.config.sarvam_policy_id, "provider_dispatch_unknown")
                settle_provider_budget(conn, ExtractionTransportAuthorization.model_validate(row["authority"]))

    def _extraction_candidate(self, target_id: UUID | None = None):
        with self.database.connect() as conn:
            return conn.execute("""SELECT e.*,t.payload AS authority FROM product.extractions e
                JOIN product.documents d ON (d.owner_key,d.id)=(e.owner_key,e.document_id)
                LEFT JOIN product.extraction_allowances a ON a.payload->'run_ids' @> jsonb_build_array(e.id::text)
                LEFT JOIN product.extraction_transport_authorizations t ON t.allowance_id=a.id
                LEFT JOIN product.extraction_provider_budgets b ON b.authorization_id=t.id
                WHERE e.payload->>'status' IN ('queued','extracting','submission_unknown')
                AND NOT product.extraction_disconnect_resolved(e.id)
                AND d.state='active' AND (d.expires_at IS NULL OR d.expires_at>clock_timestamp())
                AND e.payload->'settings'->>'provider'='sarvam'
                AND (b.authorization_id IS NULL OR b.account_evidence->>'operational_policy_id'=%s)
                AND (t.id IS NULL OR t.authorization_reference='operational-extraction-'||e.id::text)
                AND (e.payload->>'created_at')::timestamptz >= (SELECT (payload->>'approved_at')::timestamptz
                    FROM product.operational_provider_policies WHERE id=%s)
                AND (%s::uuid IS NULL OR e.id=%s)
                AND EXISTS(SELECT 1 FROM product.extraction_credit_reservations c WHERE c.run_id=e.id)
                ORDER BY CASE WHEN e.payload->>'status'='queued' THEN 1 ELSE 0 END,
                    e.payload->>'created_at',e.id LIMIT 1""", (str(self.config.sarvam_policy_id), self.config.sarvam_policy_id, target_id, target_id)).fetchone()

    def _register_extraction(self, row):
        from app.product.extraction_allowance import ExtractionAllowance, register_extraction_allowance
        from app.product.extraction_qualification import ExtractionTransportAuthorization, register_extraction_transport
        from app.product.extraction_provider_budget import (StandingExtractionProviderAccountEvidence,
            ExtractionProviderBudgetPolicy, register_extraction_provider_budget, estimated_cost_inr)
        from app.product.sarvam_extraction import _protocol
        from app.product.templates import TemplateRepository
        from app.product.extraction_provider import build_request, ExtractionProviderError
        from app.product.sarvam_extraction import TOKEN_FRAMING_GUARD
        run = ExtractionRun.model_validate(row["payload"])
        if (run.settings.provider != "sarvam" or run.settings.model not in {"gemma4", "sarvam-105b"}
                or run.settings.max_input_chars > MAX_INPUT_CHARS or run.settings.max_output_tokens > MAX_OUTPUT_TOKENS):
            raise ValueError("Extraction settings exceed the supported model context")
        with self.database.connect() as conn:
            policy = self._policy(conn, "sarvam", active=row["payload"]["status"] == "queued")
            from app.product.discovery_repository import input_schema
            schema = input_schema(conn, row)
            parsed_row = conn.execute("SELECT payload FROM product.parse_results WHERE id=%s AND owner_key=%s",
                (run.parse_result_id, row["owner_key"])).fetchone()
            source = conn.execute("""SELECT a.sha256 FROM product.documents d JOIN product.artifacts a
                ON (a.owner_key,a.id)=(d.owner_key,d.source_artifact_id) WHERE d.id=%s AND d.owner_key=%s""",
                (run.document_id, row["owner_key"])).fetchone()
        if run.status == "queued":
            request = build_request(ParseResult.model_validate(parsed_row["payload"]), schema, run.settings)
            wire = httpx.Request("POST", _protocol(run.settings)[0]+"/chat/completions", json=request).content
            if len(wire)+TOKEN_FRAMING_GUARD > MAX_INPUT_TOKENS:
                raise ExtractionProviderError("extraction_input_limit")
        if run.created_at < policy.approved_at:
            raise OperationalPolicyError("operational_legacy_queue")
        approved = run.created_at
        expires = min(approved+timedelta(days=7), policy.valid_until)
        binding = {"policy": policy.model_dump(mode="json"), "run_id": str(run.id), "owner_key": row["owner_key"],
            "source_sha256": source["sha256"], "parse_result_id": str(run.parse_result_id), "parse_sha256": run.parse_sha256,
            "template_version_id": str(run.template_version_id), "schema_sha256": fingerprint(schema),
            "settings": run.settings.model_dump(mode="json")}
        if run.purpose == "discovery":
            binding.update(purpose="discovery", discovery_contract_version=run.settings.prompt_version, template_version_id=None)
        evidence = canonical(binding)
        allowance = ExtractionAllowance(id=uuid5(policy.id, "allowance:"+str(run.id)), run_ids=(run.id,), settings=run.settings,
            max_attempts=1, max_input_chars=run.settings.max_input_chars+4096, max_output_tokens=run.settings.max_output_tokens,
            expires_at=expires)
        authority = ExtractionTransportAuthorization(id=uuid5(policy.id, "extraction:"+str(run.id)), allowance_id=allowance.id,
            owner_key=row["owner_key"], settings=run.settings, base_url=_protocol(run.settings)[0],
            credential_sha256=policy.credential_sha256, approved_at=approved, expires_at=expires,
            authorization_reference="operational-extraction-"+str(run.id), authorization_evidence_sha256=sha256(evidence).hexdigest())
        if row.get("authority") and row["authority"] != authority.model_dump(mode="json"):
            raise OperationalPolicyError("operational_policy_invalid")
        observation = self._account_evidence("sarvam")
        account = StandingExtractionProviderAccountEvidence(evidence_kind="standing_account_policy", operational_policy_id=policy.id,
            account_reference=policy.account_reference, credential_sha256=policy.credential_sha256,
            observed_at=policy.observed_at, valid_until=policy.valid_until, source_reference=policy.authorization_reference,
            source_observation_sha256=policy.account_evidence_sha256, funding_observation=policy.funding_observation,
            observed_balance=str(policy.observed_balance), observed_balance_unit=policy.observed_balance_unit,
            saved_payment_method_present=False, automatic_recharge_enabled=False)
        account_raw = account.model_dump_json().encode()
        budget = ExtractionProviderBudgetPolicy(authorization_id=authority.id, account_reference=policy.account_reference,
            account_evidence_sha256=sha256(account_raw).hexdigest(), credential_sha256=policy.credential_sha256,
            settings=run.settings, run_ids=(run.id,), max_calls=1, max_input_tokens_per_call=MAX_INPUT_TOKENS,
            max_output_tokens_per_call=run.settings.max_output_tokens,
            total_estimated_cost_inr=str(estimated_cost_inr(run.settings.model, MAX_INPUT_TOKENS, run.settings.max_output_tokens)),
            expires_at=expires)
        # Deterministic IDs/evidence make a restart between these commits safe.
        register_extraction_allowance(self.database, allowance)
        register_extraction_transport(self.database, authority, authorization_evidence=evidence)
        register_extraction_provider_budget(self.database, authority, budget, account_evidence=account_raw, account_observation=observation)
        return authority

    def _reject_queued_parse(self, row, error):
        """Only a known-unsubmitted local rejection may release customer credits."""
        from app.product.contracts import PublicError
        from app.product.lifecycle import WorkerRepository
        with self.database.connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(729041,103)")
            current = conn.execute("SELECT payload FROM product.jobs WHERE id=%s AND owner_key=%s FOR UPDATE",
                                   (row["id"], row["owner_key"])).fetchone()
            if (current is None or current["payload"]["status"] != "queued"
                    or conn.execute("SELECT 1 FROM product.worker_executions WHERE job_id=%s", (row["id"],)).fetchone()):
                return
            now = datetime.now(timezone.utc)
            job = Job.model_validate({**current["payload"], "status": "failed", "updated_at": now, "finished_at": now,
                "error": PublicError(code=error.code, message=error.message)})
            WorkerRepository._update_job(conn, job)

    def _reject_queued_extraction(self, row, code):
        """A local preflight failure has no provider attempt and releases customer credits."""
        with self.database.connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(729041,103)")
            conn.execute("SELECT pg_advisory_xact_lock(729041,107)")
            conn.execute("SELECT 1 FROM product.owners WHERE owner_key=%s FOR UPDATE", (row["owner_key"],))
            current = conn.execute("SELECT payload FROM product.extractions WHERE id=%s AND owner_key=%s FOR UPDATE",
                                   (row["id"], row["owner_key"])).fetchone()
            if current is None or current["payload"]["status"] != "queued":
                return
            if conn.execute("SELECT 1 FROM product.extraction_allowance_reservations WHERE run_id=%s", (row["id"],)).fetchone():
                return
            updated = ExtractionRun.model_validate({**current["payload"], "status": "failed", "issues": [code],
                "updated_at": datetime.now(timezone.utc)})
            conn.execute("UPDATE product.extractions SET payload=%s WHERE id=%s", (Jsonb(updated.model_dump(mode="json")), row["id"]))


class OperationalWorker(_StandingOperations):
    def __init__(self, database, storage_root, ledger_root, config, *, environ=None,
                 parse_transport=None, extraction_transport=None):
        self.database = database
        self.storage_root, self.ledger_root = Path(storage_root), Path(ledger_root)
        if (not self.storage_root.is_absolute() or not self.ledger_root.is_absolute()
                or self.storage_root == self.ledger_root or ".." in self.storage_root.parts or ".." in self.ledger_root.parts
                or self.storage_root.is_relative_to(self.ledger_root) or self.ledger_root.is_relative_to(self.storage_root)):
            raise ValueError("Separate private artifact and deletion roots are required")
        self.config = OperationalWorkerConfig.model_validate(config.model_dump(mode="json"))
        self.environ = dict(os.environ if environ is None else environ)
        for transport in (parse_transport, extraction_transport):
            if transport is not None and not isinstance(transport, httpx.MockTransport):
                raise ValueError("Injected operational transport must be an in-memory test mock")
        self.parse_transport, self.extraction_transport = parse_transport, extraction_transport

    def _account_evidence(self, provider):
        return private_bytes(self.config.account_evidence_paths[provider])

    def check(self):
        """Read-only configuration validation; no registration, claim or provider I/O."""
        from app.product.runtime_profile import RuntimeProfile, RuntimeProfileError
        if RuntimeProfile.from_env() is not RuntimeProfile.PRODUCT_WORKER_LOCAL:
            raise RuntimeProfileError()
        return self._check_policies()

    def _recover_parse_receipts(self):
        from app.product.parse_qualification import qualification_from_json
        from app.product.worker import recover_qualified_submissions
        with self.database.connect() as conn:
            rows = conn.execute("""SELECT q.payload FROM product.worker_executions e
                JOIN product.parse_qualification_reservations r ON r.job_id=e.job_id
                JOIN product.parse_qualifications q ON q.id=r.qualification_id
                WHERE e.capacity_slot=1 AND e.provider_job_id IS NULL
                  AND q.payload->>'operational_policy_id'=%s""", (str(self.config.llama_policy_id),)).fetchall()
        for row in rows:
            recover_qualified_submissions(self.database, self.storage_root, self.ledger_root,
                                           qualification_from_json(json.dumps(row["payload"])))

    async def tick(self):
        """One pass; known provider IDs may poll, uncertain submissions never POST."""
        # A sleeping Mac worker may have passed startup checks before cutover.
        # Hold the shared side of install_stopped_deployment's migration lock
        # through the scan. Read the schema in a fresh snapshot after locking.
        with self.database.connect() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ ONLY")
            if not conn.execute(
                "SELECT pg_try_advisory_xact_lock_shared(729041,102) AS held"
            ).fetchone()["held"]:
                raise MigrationError("Local worker blocked by a migration")
            if not conn.execute("""SELECT
                to_regclass('product.cloud_run_outbox') IS NULL
                AND to_regclass('product.cloud_run_deployment') IS NULL
                AND NOT EXISTS (SELECT 1 FROM product.schema_migrations WHERE version >= '028')
                AS local_schema""").fetchone()["local_schema"]:
                raise MigrationError("Local worker requires the pre-cutover schema")
            return await self._scan()

    async def _scan(self):
        from app.product.worker import run_qualified
        from app.product.extraction_qualification import run_qualified_extraction
        from app.product.extraction_provider import ExtractionProviderError
        from app.product.document_processes import DocumentProcessRepository
        from app.product.repository import ProductRepository
        from app.product.storage_configuration import create_artifact_store
        from app.product.retention import LocalDeletionLedger
        processes = DocumentProcessRepository(ProductRepository(self.database,
            create_artifact_store(self.storage_root, environ=self.environ), enforce_customer_quotas=True,
            enforce_resource_limits=True, deletion_ledger=LocalDeletionLedger(self.ledger_root)))
        results, active = {}, False
        active |= processes.advance()
        self._recover_parse_receipts()
        self._settle_parses()
        self._settle_extractions()
        for provider in ("llamaparse", "sarvam"):
            if getattr(self, "_stop_requested", lambda: False)():
                break
            try:
                row = self._parse_candidate() if provider == "llamaparse" else self._extraction_candidate()
                if row is None:
                    continue
                if provider == "llamaparse":
                    authority = self._register_parse(row)
                    outcome = await run_qualified(self.database, self.storage_root, self.ledger_root, authority,
                        steps=1, key_provider=lambda: self.environ.get("LLAMA_CLOUD_API_KEY", ""), transport=self.parse_transport)
                    results[provider] = outcome["outcomes"]
                    self._settle_parses()
                    with self.database.connect() as conn:
                        status = conn.execute("SELECT payload->>'status' AS status FROM product.jobs WHERE id=%s", (row["id"],)).fetchone()["status"]
                    active |= status in {"submitting", "running", "cancel_requested"}
                    # Completed work may leave more already-queued work without another wake.
                    active |= status in {"succeeded", "failed", "cancelled"}
                else:
                    authority = self._register_extraction(row)
                    env = {**self.environ, "TAFFYBOP_EXTRACTION_MODEL": authority.settings.model,
                        "TAFFYBOP_EXTRACTION_BASE_URL": authority.base_url, "TAFFYBOP_EXTRACTION_ENDPOINT_KIND": "remote_https"}
                    result = await run_qualified_extraction(self.database, self.storage_root, self.ledger_root, authority,
                        transport=self.extraction_transport, environ=env)
                    results[provider] = result.status if result else "idle"
                    active |= result is not None and result.status != "submission_unknown"
                    active |= row["payload"]["status"] == "extracting"
            except ExtractionProviderError as exc:
                if provider != "sarvam" or exc.ambiguous:
                    raise
                self._reject_queued_extraction(row, exc.code)
                results[provider] = exc.code
                active = True  # Continue any other queued work after the local rejection.
            except OperationalPolicyError as exc:
                if row is not None and row["payload"]["status"] == "queued":
                    if provider == "llamaparse":
                        self._reject_queued_parse(row, exc)
                    else:
                        self._reject_queued_extraction(row, exc.code)
                    active = True  # Release remaining definitely unsubmitted queue entries too.
                results[provider] = exc.code
        if not getattr(self, "_stop_requested", lambda: False)():
            active |= processes.advance()
        return {"active": active, "outcomes": results}

    def wake_stamp(self):
        try:
            info = self.config.wake_path.stat()
            return info.st_mtime_ns, info.st_ino, info.st_size
        except FileNotFoundError:
            return None

    async def watch(self, *, stop_requested=lambda: False):
        """Local wake checks do not keep hosted compute awake while idle."""
        import fcntl
        import psycopg
        lock_path = self.config.wake_path.with_name(self.config.wake_path.name+".worker.lock")
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        self._stop_requested = stop_requested
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            stamp, next_scan, active = self.wake_stamp(), 0.0, False
            validated, retrying, retry_delay = False, False, 5.0
            while not stop_requested():
                current_stamp = self.wake_stamp()
                current = time.monotonic()
                if (current_stamp != stamp and not retrying) or current >= next_scan:
                    stamp = current_stamp
                    try:
                        if not validated:
                            self.check()
                            validated = True
                        result = await self.tick()
                        active = result["active"]
                    except MigrationError:
                        raise  # A pre-cutover worker must stop even after a successful startup.
                    except Exception as exc:
                        # Configuration/binding errors still fail closed. A
                        # transient database connection failure at startup is
                        # recoverable without bypassing the initial check.
                        if not validated and not isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError)):
                            raise
                        # Never print provider response/credentials; durable intents remain.
                        print(json.dumps({"worker_error_type": type(exc).__name__}), flush=True)
                        active = False
                        retrying = True
                        next_scan = time.monotonic() + retry_delay
                        retry_delay = min(30.0, retry_delay * 2)
                    else:
                        retrying, retry_delay = False, 5.0
                        next_scan = time.monotonic() + (self.config.poll_seconds if active else self.config.recovery_seconds)
                await asyncio.sleep(0.5)
        finally:
            os.close(fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Persistent local worker under registered free-account policies")
    parser.add_argument("--config", type=Path, required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true")
    action.add_argument("--watch", action="store_true")
    args = parser.parse_args(argv)
    try:
        from app.product.worker import _preflight
        config = OperationalWorkerConfig.model_validate_json(private_bytes(args.config, 65536))
        database, storage = _preflight()
        worker = OperationalWorker(database, storage, os.environ.get("TAFFYBOP_DELETION_LEDGER_ROOT", ""), config)
        if args.check:
            print(json.dumps(worker.check()))
        else:
            asyncio.run(worker.watch())
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(json.dumps({"worker_error_type": type(exc).__name__}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
