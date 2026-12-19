"""Separate worker with simulation and a finite operator-governed qualification.

Live execution stays closed until an exact policy, scope and independently
reviewed evidence are registered. Simulation never consults a key or transport.
"""

import argparse
import asyncio
from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
import random

import httpx
import psycopg
from pydantic import ValidationError

from app.product.allowance import AllowanceError, TestAllowance, allowance_summary, register_allowance
from app.product.database import Database, MigrationError
from app.product.lifecycle import StaleClaim, WorkerRepository
from app.product.provider import LlamaParseProvider, ParseProvider, ProviderError
from app.product.parse_qualification import (
    QualificationError, qualification_from_json, qualification_summary,
    register_parse_qualification, validated_qualification,
)
from app.product.repository import ProductRepository, ResourceNotFound
from app.product.runtime_profile import LocalProviderLock, RuntimeProfile, RuntimeProfileError
from app.product.simulated_provider import SIMULATION_OUTCOMES, SimulatedParseProvider
from app.product.storage import ArtifactStorageError
from app.product.storage_configuration import create_artifact_store
from app.product.retention import LocalDeletionLedger


class Worker:
    def __init__(self, repository: WorkerRepository, provider: ParseProvider, *, submission_journal=None):
        self.repository = repository
        self.provider = provider
        self.submission_journal = submission_journal

    async def step(self) -> str:
        """Private injected-dispatch step; process runners must hold admission."""
        claim = self.repository.claim()
        if claim is None:
            return "idle"
        if claim.provider_job_id is None:
            try:
                document, data = self.repository.source(claim)
            except (ResourceNotFound, ArtifactStorageError, OSError):
                self.repository.reject(claim, pause=True)
                return "source_unavailable"
            binding = None
            if self.submission_journal is not None:
                if self.submission_journal.read(claim.job.id) is not None:
                    raise QualificationError()  # A receipt must be recovered, never submitted again.
                binding = self.repository.submission_binding(claim, document, data)
            try:
                submission = await self.provider.submit(data, document.display_name, document.source.media_type, claim.job.settings)
            except ProviderError as exc:
                if exc.ambiguous:
                    self.repository.unknown(claim)
                    return "submission_unknown"
                # Stop backlog admission on definitive rejection. An operator
                # must address configuration/credits; no automatic POST retry.
                self.repository.reject(claim, pause=True)
                return "submission_rejected"
            except BaseException:
                # Includes task cancellation after send. A killed process is
                # recovered by lease expiry into the same uncertain state.
                self.repository.unknown(claim)
                raise
            if self.submission_journal is not None:
                self.submission_journal.record(binding, submission)
            self.repository.accepted(claim, submission.provider_job_id)
            return "accepted"
        try:
            observation = await self.provider.poll(claim.provider_job_id)
        except ProviderError:
            self.repository.poll_later(claim, error=True, delay_seconds=random.uniform(2, 5))
            return "poll_unavailable"
        if observation.status in {"COMPLETED", "FAILED", "CANCELLED"}:
            completed = self.repository.complete(claim, observation)
            return completed.status
        if observation.status not in {"PENDING", "RUNNING"}:
            self.repository.poll_later(claim, error=True)
            return "poll_unavailable"
        self.repository.poll_later(claim, delay_seconds=random.uniform(3, 7))
        return "running"

    async def run(self, *, idle_seconds: float = 1):
        if not 0.1 <= idle_seconds <= 30:
            raise ValueError("Invalid worker idle interval")
        if RuntimeProfile.from_env() is not RuntimeProfile.PRODUCT_WORKER_LOCAL:
            raise RuntimeProfileError()
        with LocalProviderLock(RuntimeProfile.PRODUCT_WORKER_LOCAL):
            while True:
                try:
                    await self.step()
                except StaleClaim:
                    # A stale worker cannot overwrite a later claim or free a slot.
                    pass
                await asyncio.sleep(idle_seconds)


def _preflight():
    if RuntimeProfile.from_env() is not RuntimeProfile.PRODUCT_WORKER_LOCAL:
        raise RuntimeProfileError()
    dsn = os.environ.get("TAFFYBOP_DATABASE_URL")
    storage_root = os.environ.get("TAFFYBOP_ARTIFACT_ROOT")
    if not dsn or not storage_root or not Path(storage_root).is_absolute():
        raise ValueError("Private database URL and absolute artifact root are required")
    database = Database.from_env()
    # Read-only verification, including checksums; no implicit migrations,
    # storage creation, allowance registration or profile-journal mutations.
    with database.connect() as conn:
        installed = {row["version"]: row["sha256"] for row in conn.execute(
            "SELECT version,sha256 FROM product.schema_migrations")}
        expected = {path.name: sha256(path.read_bytes()).hexdigest()
                    for path in Path(__file__).with_name("migrations").glob("[0-9][0-9][0-9]_*.sql")}
        if not expected or installed != expected:
            raise MigrationError("Apply and verify product migrations explicitly")
        for table in ("worker_executions", "test_allowances", "test_allowance_reservations"):
            if conn.execute("SELECT to_regclass(%s) AS name", ("product." + table,)).fetchone()["name"] is None:
                raise MigrationError("Required worker table is missing")
    return database, Path(storage_root)


async def run_simulated(database, storage_root, allowance, *, steps=4, idle_seconds=0.1, outcome="completed"):
    """Bounded packaged dispatch, with lock and durable admission before work."""
    if type(steps) is not int or not 1 <= steps <= 1000 or not 0.1 <= idle_seconds <= 30:
        raise ValueError("Invalid finite worker interval or step count")
    if RuntimeProfile.from_env() is not RuntimeProfile.PRODUCT_WORKER_LOCAL:
        raise RuntimeProfileError()
    allowance = TestAllowance.model_validate(allowance.model_dump())
    provider = SimulatedParseProvider(outcome)
    with LocalProviderLock(RuntimeProfile.PRODUCT_WORKER_LOCAL):
        register_allowance(database, allowance)
        repository = WorkerRepository(ProductRepository(database, create_artifact_store(storage_root)), allowance=allowance)
        worker = Worker(repository, provider)
        outcomes = Counter()
        for index in range(steps):
            try:
                outcomes[await worker.step()] += 1
            except StaleClaim:
                outcomes["stale_claim"] += 1
            if index + 1 < steps:
                await asyncio.sleep(idle_seconds)
        return {"evidence_kind": "authored simulation only; not a live parse", "worker_pid": os.getpid(),
            "steps": steps, "outcomes": dict(outcomes), "simulated_submit_calls": provider.submissions,
            "simulated_poll_calls": provider.polls, "real_provider_http_calls": 0,
            "allowance": allowance_summary(database, allowance)}


async def run_qualified(database, storage_root, ledger_root, authorization, *, steps=4, idle_seconds=0.1,
                        key_provider=None, transport=None):
    """Future finite qualification, never implicit admission or a billing proof.

    Caller-supplied transports are restricted to explicit in-memory test mocks.
    The ordinary network transport is constructed only after registered scope,
    independent evidence registration, the profile fence and key binding pass.
    No real authorization was supplied for the current development run.
    """
    if (type(steps) is not int or not 1 <= steps <= 1000 or not 0.1 <= idle_seconds <= 30
            or RuntimeProfile.from_env() is not RuntimeProfile.PRODUCT_WORKER_LOCAL
            or transport is not None and not isinstance(transport, httpx.MockTransport)):
        raise QualificationError()
    authorization = validated_qualification(authorization)
    qualification_summary(database, authorization)  # requires exact registered authority before keys/storage/transport
    storage_root, ledger_root = Path(storage_root), Path(ledger_root)
    if (not storage_root.is_absolute() or ".." in storage_root.parts
            or not ledger_root.is_absolute() or ".." in ledger_root.parts
            or storage_root == ledger_root or storage_root.is_relative_to(ledger_root) or ledger_root.is_relative_to(storage_root)):
        raise QualificationError()
    with LocalProviderLock(RuntimeProfile.PRODUCT_WORKER_LOCAL) as provider_lock:
        # Capture once: an environment change cannot silently switch account
        # identity during submission or known-ID recovery.
        key = (key_provider() if key_provider is not None else os.environ.get("LLAMA_CLOUD_API_KEY", "")).strip()
        if not key or sha256(key.encode()).hexdigest() != authorization.credential_sha256:
            raise QualificationError()
        product = ProductRepository(database, create_artifact_store(storage_root), enforce_customer_quotas=True,
            enforce_resource_limits=True, deletion_ledger=LocalDeletionLedger(ledger_root))
        repository = WorkerRepository(product, qualification=authorization,
            synthetic_for_mock=isinstance(transport, httpx.MockTransport))
        from app.product.submission_journal import SubmissionJournal
        journal = SubmissionJournal(provider_lock.path.parent / "accepted-submissions")
        for job_id in authorization.job_ids:
            receipt = journal.read(job_id)
            if receipt is not None:
                repository.recover_submission_receipt(receipt)
        worker = Worker(repository, LlamaParseProvider(key_provider=lambda: key, transport=transport,
            disable_cache=getattr(authorization, "disable_cache", None) is True), submission_journal=journal)
        outcomes = Counter()
        for index in range(steps):
            try:
                outcomes[await worker.step()] += 1
            except StaleClaim:
                outcomes["stale_claim"] += 1
            if index + 1 < steps:
                await asyncio.sleep(idle_seconds)
        return {"evidence_kind": "unverified", "steps": steps, "outcomes": dict(outcomes),
                "qualification": qualification_summary(database, authorization)}


def recover_qualified_submissions(database, storage_root, ledger_root, authorization):
    """Replay recorded acceptance only, before unknown usage can be settled."""
    from app.product.submission_journal import SubmissionJournal
    authorization = validated_qualification(authorization)
    if RuntimeProfile.from_env() is not RuntimeProfile.PRODUCT_WORKER_LOCAL:
        raise RuntimeProfileError()
    with LocalProviderLock(RuntimeProfile.PRODUCT_WORKER_LOCAL) as provider_lock:
        journal = SubmissionJournal(provider_lock.path.parent / "accepted-submissions")
        receipts = [receipt for job_id in authorization.job_ids if (receipt := journal.read(job_id)) is not None]
        if not receipts:
            return 0
        product = ProductRepository(database, create_artifact_store(Path(storage_root)), enforce_customer_quotas=True,
            enforce_resource_limits=True, deletion_ledger=LocalDeletionLedger(Path(ledger_root)))
        repository = WorkerRepository(product, qualification=authorization)
        return sum(repository.recover_submission_receipt(receipt) for receipt in receipts)


def _bounded_file(path, maximum):
    with path.open("rb") as handle:
        data = handle.read(maximum + 1)
    if not data or len(data) > maximum:
        raise QualificationError()
    return data


def main():
    parser = argparse.ArgumentParser(description="Private worker; live qualification requires registered independent authorization")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true")
    action.add_argument("--run-simulated", action="store_true")
    action.add_argument("--run-live", action="store_true", help="Requires exact registered policy authorization and reviewed account/billing evidence")
    action.add_argument("--register-qualification", type=Path, metavar="FILE", help="Record independently reviewed authorization/evidence; never dispatch")
    action.add_argument("--check-qualification", type=Path, metavar="FILE", help="Read exact registered authorization and cumulative consumption; never dispatch")
    parser.add_argument("--authorization", type=Path, help="Exact registered finite qualification manifest for --run-live")
    parser.add_argument("--authorization-evidence", type=Path, help="Private explicit authorization evidence, only for registration")
    parser.add_argument("--billing-evidence", type=Path, help="Private independently verified provider billing assurance, only for registration")
    parser.add_argument("--account-evidence", type=Path, help="Private recent account-condition evidence for the explicit free-credit policy, only for registration")
    parser.add_argument("--allowance", type=Path, help="Explicit finite simulated allowance JSON")
    parser.add_argument("--steps", type=int, default=4)
    parser.add_argument("--idle-seconds", type=float, default=0.1)
    parser.add_argument("--simulation-outcome", choices=SIMULATION_OUTCOMES, default="completed")
    args = parser.parse_args()
    if args.run_live and args.authorization is None:
        parser.exit(2, "Live execution is unavailable: register explicit policy authorization and its required account/billing evidence first. Base price estimates are insufficient.\n")
    if args.authorization is not None and not args.run_live:
        parser.error("--authorization belongs to --run-live")
    if bool(args.authorization_evidence or args.billing_evidence or args.account_evidence) and not args.register_qualification:
        parser.error("Evidence files belong to --register-qualification")
    if args.billing_evidence is not None and args.account_evidence is not None:
        parser.error("Choose the policy's billing evidence or account evidence, never both")
    if args.register_qualification and (args.authorization_evidence is None
                                       or args.billing_evidence is None and args.account_evidence is None):
        parser.error("Registration requires independently reviewed authorization and policy-specific evidence files")
    if args.allowance is not None and not args.run_simulated:
        parser.error("--allowance belongs to --run-simulated")
    if args.check and args.allowance is not None:
        parser.error("--allowance belongs to --run-simulated")
    if args.run_simulated and args.allowance is None:
        parser.error("--run-simulated requires --allowance")
    try:
        allowance = None
        authorization_file = args.authorization or args.register_qualification or args.check_qualification
        authorization = (qualification_from_json(_bounded_file(authorization_file, 65536))
                         if authorization_file else None)
        if not 1 <= args.steps <= 1000 or not 0.1 <= args.idle_seconds <= 30:
            raise ValueError("Invalid finite runner bounds")
        if args.run_simulated:
            # Bound input even for a mistakenly selected large local file.
            with args.allowance.open("rb") as handle:
                raw = handle.read(65537)
            if len(raw) > 65536:
                raise ValueError("Allowance file exceeds limit")
            allowance = TestAllowance.model_validate_json(raw)
            if not 1 <= args.steps <= 1000 or not 0.1 <= args.idle_seconds <= 30:
                raise ValueError("Invalid finite runner bounds")
        database, storage_root = _preflight()
        if args.register_qualification:
            register_parse_qualification(database, authorization,
                authorization_evidence=_bounded_file(args.authorization_evidence, 2 * 1024 * 1024),
                billing_evidence=_bounded_file(args.billing_evidence, 2 * 1024 * 1024) if args.billing_evidence else None,
                account_evidence=_bounded_file(args.account_evidence, 2 * 1024 * 1024) if args.account_evidence else None)
            print(json.dumps(qualification_summary(database, authorization), default=str, sort_keys=True))
        elif args.check_qualification:
            print(json.dumps(qualification_summary(database, authorization), default=str, sort_keys=True))
        elif args.run_live:
            result = asyncio.run(run_qualified(database, storage_root,
                Path(os.environ.get("TAFFYBOP_DELETION_LEDGER_ROOT", "")), authorization,
                steps=args.steps, idle_seconds=args.idle_seconds))
            print(json.dumps(result, default=str, sort_keys=True))
        elif args.check:
            print("Product worker profile/database preflight passed; storage, allowance and admission lock not exercised. Live execution disabled.")
        else:
            result = asyncio.run(run_simulated(database, storage_root, allowance, steps=args.steps,
                idle_seconds=args.idle_seconds, outcome=args.simulation_outcome))
            print(json.dumps(result, default=str, sort_keys=True))
    except (psycopg.Error, MigrationError, RuntimeProfileError, AllowanceError, ArtifactStorageError,
            OSError, ValueError, ValidationError):
        parser.exit(1, "Worker command failed; inspect private profile/database/storage and finite simulated allowance configuration.\n")
    except KeyboardInterrupt:
        parser.exit(130, "Worker stopped; durable capacity and allowance reservations are retained.\n")


if __name__ == "__main__":
    main()
