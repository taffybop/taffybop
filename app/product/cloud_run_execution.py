"""One durable transition per authenticated, fenced Cloud Run notification.

The dispatcher owns the inter-instance fence, delivery idempotency and scheduling.
This module does not create tasks, trust entity IDs from HTTP, scan another owner's
queue, or run a local worker loop. Only an unchanged, pending state needs an
explicit continuation. Changes already emit a transactional notification.
"""
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from hashlib import sha256
from types import MappingProxyType
from uuid import UUID

import httpx

from app.product.cloud_run_outbox import CloudRunOutbox, Notification
from app.product.control_storage import R2ControlStore, RemoteDeletionLedger, RemoteSubmissionJournal
from app.product.document_processes import DocumentProcessRepository
from app.product.extraction_provider import ExtractionProviderError
from app.product.extraction_qualification import _run_qualified_extraction
from app.product.lifecycle import StaleClaim, WorkerRepository
from app.product.operational_policy import OperationalPolicyError
from app.product.operational_worker import _StandingOperations
from app.product.parse_qualification import (
    QualificationError, StandingFreeCreditParseAuthorization, qualification_summary,
)
from app.product.provider import LlamaParseProvider, ProviderError
from app.product.r2_storage import R2ArtifactStore
from app.product.repository import ProductRepository
from app.product.worker import Worker


@dataclass(frozen=True)
class ExecutionResult:
    outcome: str
    continuation_seconds: int | None = None


@dataclass(frozen=True)
class _PolicyPins:
    llama_policy_id: UUID
    sarvam_policy_id: UUID


class CloudRunExecutionError(ValueError):
    def __init__(self):
        super().__init__("Cloud worker binding or ownership unavailable")


class CloudRunExecution(_StandingOperations):
    def __init__(self, product: ProductRepository, journal: RemoteSubmissionJournal, *,
                 llama_policy_id: UUID, sarvam_policy_id: UUID, account_evidence: Mapping[str, bytes],
                 environ: Mapping[str, str], parse_transport=None, extraction_transport=None):
        if (not isinstance(llama_policy_id, UUID) or not isinstance(sarvam_policy_id, UUID)
                or llama_policy_id == sarvam_policy_id or set(account_evidence) != {"llamaparse", "sarvam"}
                or any(type(raw) is not bytes or not 0 < len(raw) <= 2 * 1024 * 1024 for raw in account_evidence.values())
                or any(t is not None and not isinstance(t, httpx.MockTransport)
                       for t in (parse_transport, extraction_transport))):
            raise CloudRunExecutionError()
        self.product, self.journal = product, journal
        self._remote_only()
        self.database = product.database
        self.config = _PolicyPins(llama_policy_id, sarvam_policy_id)
        self.environ = MappingProxyType(dict(environ))
        self._observations = MappingProxyType(dict(account_evidence))
        self.parse_transport, self.extraction_transport = parse_transport, extraction_transport
        self.processes = DocumentProcessRepository(product)
        self.outbox = CloudRunOutbox(self.database)

    def _account_evidence(self, provider):
        return self._observations[provider]

    def _remote_only(self):
        repo = self.product
        if (not isinstance(repo, ProductRepository) or not isinstance(repo.storage, R2ArtifactStore)
                or repo.enforce_customer_quotas is not True or repo.enforce_resource_limits is not True
                or not isinstance(repo.deletion_ledger, RemoteDeletionLedger)
                or not isinstance(self.journal, RemoteSubmissionJournal)):
            raise CloudRunExecutionError()
        ledger = repo.deletion_ledger
        if (not isinstance(ledger.store, R2ControlStore) or not isinstance(self.journal.store, R2ControlStore)
                or ledger.store.namespace != self.journal.store.namespace
                or ledger.identity != self.journal.identity
                or ledger.ready_manifest_sha256 != self.journal.ready_manifest_sha256):
            raise CloudRunExecutionError()

    def check(self):
        """Read-only pins. Expiry blocks new dispatch, never known-ID recovery."""
        self._remote_only()
        with self.database.connect() as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            row = conn.execute("SELECT ledger_id FROM product.deletion_ledger_binding WHERE singleton").fetchone()
            if row is None or row["ledger_id"] != self.journal.identity:
                raise CloudRunExecutionError()
        self.product.deletion_ledger.require_ready()
        if self.journal.store is not self.product.deletion_ledger.store:
            self.journal.require_ready()
        return self._check_policies()

    async def execute(self, notification: Notification, *, assert_ownership: Callable[[], None]) -> ExecutionResult:
        if (not callable(assert_ownership) or not isinstance(notification, Notification)
                or self.outbox.get(notification.id) != notification):
            raise CloudRunExecutionError()

        def guard():
            if assert_ownership() is not None:
                raise CloudRunExecutionError()

        guard()
        self.check()
        guard()
        target = notification.entity_id
        if notification.entity_kind == "process":
            changed = self.processes.advance(limit=1, process_id=target)
            if changed:
                return ExecutionResult("advanced")
            with self.database.connect() as conn:
                queued = conn.execute("""SELECT 1 FROM product.document_processes WHERE id=%s
                    AND payload->>'status'='queued'""", (target,)).fetchone()
            return ExecutionResult("waiting", 5) if queued else ExecutionResult("idle")
        if notification.entity_kind == "parse":
            return await self._parse(target, guard)
        if notification.entity_kind == "extraction":
            return await self._extraction(target, guard)
        raise CloudRunExecutionError()

    def _parent(self, target, stage, guard):
        # A child can become terminal before its parent was linked. The link
        # itself emits a fresh process notification, covering that crash window.
        field = "parse_job_id" if stage == "parse" else "extraction_id"
        with self.database.connect() as conn:
            parents = conn.execute("""SELECT id FROM product.document_processes
                WHERE payload->>'stage'=%s AND payload->>%s=%s LIMIT 2""",
                (stage, field, str(target))).fetchall()
        if len(parents) > 1:
            raise CloudRunExecutionError()
        if parents:
            guard()
            self.processes.advance(limit=1, process_id=parents[0]["id"])

    def _other_unsettled(self, policy_id, target):
        # Terminal persistence and accounting commit separately. A dropped
        # worker can leave a free slot before the old usage (and possible
        # halt) is recorded. Only that operation's own event can settle it.
        with self.database.connect() as conn:
            return conn.execute("""SELECT 1 FROM product.operational_provider_reservations r
                LEFT JOIN product.operational_provider_outcomes o ON o.operation_id=r.operation_id
                WHERE r.policy_id=%s AND r.operation_id<>%s AND o.operation_id IS NULL LIMIT 1""",
                (policy_id, target)).fetchone() is not None

    async def _parse(self, target, guard):
        row = self._parse_candidate(target)
        outcome = "idle"
        if row:
            if (row["payload"]["status"] == "queued"
                    and self._other_unsettled(self.config.llama_policy_id, target)):
                return ExecutionResult("waiting", 5)
            try:
                outcome = await self._parse_step(target, row, guard)
            except OperationalPolicyError as exc:
                if row["payload"]["status"] != "queued":
                    raise
                guard()
                self._reject_queued_parse(row, exc)
                outcome = exc.code
            except StaleClaim:
                outcome = "stale_claim"
        guard()
        # Accepted receipts must be reconciled BEFORE unknown settlement.
        self._settle_parses(target)
        with self.database.connect() as conn:
            state = conn.execute("""SELECT j.payload->>'status' AS status,
                EXISTS(SELECT 1 FROM product.worker_executions other
                    WHERE other.capacity_slot=1 AND other.job_id<>j.id) AS waiting_for_slot,
                ceil(extract(epoch FROM (greatest(e.next_poll_at,e.lease_until)-clock_timestamp()))) AS delay
                FROM product.jobs j LEFT JOIN product.worker_executions e ON e.job_id=j.id
                WHERE j.id=%s""", (target,)).fetchone()
        if state["status"] not in {"queued", "submitting", "running", "cancel_requested"}:
            self._parent(target, "parse", guard)
        elif row is None:
            # Do not chain notifications for legacy jobs that this worker
            # cannot adopt or sources already excluded by the retention rules.
            if state["status"] == "queued" and state["waiting_for_slot"]:
                return ExecutionResult("waiting", 5)
        elif state["status"] == row["payload"]["status"]:
            delay = state["delay"]
            return ExecutionResult(outcome, 5 if delay is None else max(1, min(300, int(delay))))
        return ExecutionResult(outcome)

    async def _parse_step(self, target, row, guard):
        guard()
        if row["payload"]["status"] == "queued":
            with self.database.connect() as conn:
                self._policy(conn, "llamaparse")
        authority = self._register_parse(row)
        key = self.environ["LLAMA_CLOUD_API_KEY"].strip()
        if (not isinstance(authority, StandingFreeCreditParseAuthorization)
                or authority.operational_policy_id != self.config.llama_policy_id
                or authority.job_ids != (target,) or authority.owner_key != row["owner_key"]
                or authority.credential_sha256 != sha256(key.encode()).hexdigest()):
            raise QualificationError()
        qualification_summary(self.database, authority)
        repository = WorkerRepository(self.product, qualification=authority,
            synthetic_for_mock=isinstance(self.parse_transport, httpx.MockTransport))
        receipt = self.journal.read(target)
        if receipt is not None:
            guard()
            if repository.recover_submission_receipt(receipt):
                return "recovered"

        def check_dispatch():
            # Fetching the source and reading the independent journal can
            # straddle a halt or policy deadline after the claim commits.
            try:
                with self.database.connect() as conn:
                    self._policy(conn, "llamaparse")
                    if conn.execute("SELECT clock_timestamp() >= %s AS expired",
                                    (authority.expires_at,)).fetchone()["expired"]:
                        raise OperationalPolicyError("operational_policy_expired")
            except OperationalPolicyError as exc:
                raise ProviderError(exc.code, exc.message) from None
            guard()

        class FencedParser(LlamaParseProvider):
            async def submit(self, *args, **kwargs):
                check_dispatch()
                return await super().submit(*args, **kwargs)

            async def poll(self, *args, **kwargs):
                guard()
                return await super().poll(*args, **kwargs)

        parser = FencedParser(key_provider=lambda: key, transport=self.parse_transport,
                              disable_cache=authority.disable_cache is True)
        guard()
        return await Worker(repository, parser, submission_journal=self.journal).step()

    async def _extraction(self, target, guard):
        self._settle_extractions(target)
        row = self._extraction_candidate(target)
        outcome = "idle"
        if row is not None and row["payload"]["status"] == "queued":
            with self.database.connect() as conn:
                busy = conn.execute("""SELECT 1 FROM product.extractions
                    WHERE payload->>'status' IN ('extracting','submission_unknown')
                    AND NOT product.extraction_disconnect_resolved(id) LIMIT 1""").fetchone()
            if busy or self._other_unsettled(self.config.sarvam_policy_id, target):
                return ExecutionResult("waiting", 5)
            try:
                guard()
                authority = self._register_extraction(row)
                env = {**self.environ, "TAFFYBOP_EXTRACTION_MODEL": authority.settings.model,
                    "TAFFYBOP_EXTRACTION_BASE_URL": authority.base_url, "TAFFYBOP_EXTRACTION_ENDPOINT_KIND": "remote_https"}
                result = await _run_qualified_extraction(self.database, authority, product_factory=lambda: self.product,
                    environ=env, transport=self.extraction_transport, assert_ownership=guard)
                outcome = result.status if result else "idle"
            except (OperationalPolicyError, ExtractionProviderError) as exc:
                if isinstance(exc, ExtractionProviderError) and exc.ambiguous:
                    raise
                guard()
                self._reject_queued_extraction(row, exc.code)
                outcome = exc.code
            guard()
            self._settle_extractions(target)
        with self.database.connect() as conn:
            state = conn.execute("""SELECT payload->>'status' AS status,
                ceil(extract(epoch FROM (lease_until-clock_timestamp()))) AS delay
                FROM product.extractions WHERE id=%s""", (target,)).fetchone()
        if state["status"] not in {"queued", "extracting"}:
            self._parent(target, "extract", guard)
        elif row is not None and state["status"] == row["payload"]["status"]:
            return ExecutionResult(outcome, max(1, min(300, int(state["delay"] or 5))))
        return ExecutionResult(outcome)
