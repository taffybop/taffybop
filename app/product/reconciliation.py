"""Privileged operator reconciliation: attach an already accepted provider ID.

Never infer nonacceptance from a timeout, never recreate the job, and never free
capacity here. The operator must independently correlate the provider identity
with this submission and retain the private evidence whose hash is recorded.
This module makes no network call and is not exposed as a customer HTTP route.
"""

import re
from uuid import UUID

from app.product.contracts import Job
from app.product.lifecycle import WorkerRepository
from app.product.repository import PersistenceConflict, ResourceNotFound


def attach_provider_identity(repository, job_id: UUID, *, provider_job_id: str,
                             evidence_sha256: str, operator_reference: str) -> Job:
    if (not isinstance(job_id, UUID)
            or not isinstance(provider_job_id, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", provider_job_id) is None
            or not isinstance(evidence_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", evidence_sha256) is None
            or not isinstance(operator_reference, str) or not 8 <= len(operator_reference) <= 200
            or not operator_reference.isprintable()):
        raise ValueError("Supply the existing job ID, verified provider ID and retained evidence reference/hash")
    with repository.database.connect() as conn:
        WorkerRepository._serialize(conn)
        execution = conn.execute("SELECT * FROM product.worker_executions WHERE job_id=%s FOR UPDATE", (job_id,)).fetchone()
        if execution is None:
            raise ResourceNotFound()
        _, job = WorkerRepository._job(conn, job_id)
        audit = conn.execute("SELECT * FROM product.submission_reconciliations WHERE job_id=%s", (job_id,)).fetchone()
        if audit:
            if (audit["provider_job_id"], audit["evidence_sha256"], audit["operator_reference"]) != (provider_job_id,evidence_sha256,operator_reference):
                raise PersistenceConflict("This submission already has different reconciliation evidence")
            return job
        if (job.status != "submission_unknown" or execution["provider_job_id"] is not None
                or execution["capacity_slot"] != 1):
            raise PersistenceConflict("Only an unresolved submission can be reconciled")
        # Independent corroboration is an operator responsibility. No optional
        # 'not accepted' command can silently discharge uncertain billed work.
        now = max(WorkerRepository._now(), job.updated_at)
        job = Job.model_validate({**job.model_dump(), "status": "cancel_requested" if job.cancellation_requested_at else "running",
                                  "updated_at": now})
        WorkerRepository._update_job(conn, job)
        conn.execute("""UPDATE product.worker_executions SET provider_job_id=%s,claim_token=NULL,
            lease_until=NULL,next_poll_at=clock_timestamp() WHERE job_id=%s""", (provider_job_id,job_id))
        conn.execute("""INSERT INTO product.submission_reconciliations(job_id,provider_job_id,evidence_sha256,operator_reference)
            VALUES (%s,%s,%s,%s)""", (job_id,provider_job_id,evidence_sha256,operator_reference))
        return job
