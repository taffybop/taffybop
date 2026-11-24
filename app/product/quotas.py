"""Versioned customer credits with atomic reservation and immutable settlement.

These are TaffyBop units, not provider credits or a provider-invoice guarantee.
Validated source pages determine the fixed debit; success charges the reserved
amount, definite failure/confirmed cancellation releases it, and uncertainty
retains it. Old periods and their reservations are never reset or overwritten.
Plan registration/assignment are trusted administrative operations, not routes.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field, StringConstraints
from psycopg.types.json import Jsonb

from app.product.contracts import Contract, Job, Mode
from app.product.database import Database


Credit = Annotated[Decimal, Field(ge=0, le=1000000000, max_digits=16, decimal_places=6, allow_inf_nan=False)]
Rate = Annotated[Decimal, Field(gt=0, le=1000000, max_digits=13, decimal_places=6, allow_inf_nan=False)]
PlanID = Annotated[str, StringConstraints(strict=True, pattern=r"^[a-z][a-z0-9_-]{0,63}$")]


class QuotaError(ValueError):
    def __init__(self, code: str, message: str):
        self.code, self.message = code, message
        super().__init__(message)


class QuotaPlan(Contract):
    plan_id: PlanID
    version: Annotated[int, Field(strict=True, ge=1, le=2147483647)]
    credit_limit: Credit
    period: Literal["daily", "monthly", "nonrenewing"]
    rule_version: Annotated[str, StringConstraints(strict=True, pattern=r"^[a-zA-Z0-9._/-]{1,80}$")]
    credits_per_page: Annotated[dict[Mode, Rate], Field(min_length=1, max_length=3)]
    # None preserves existing plan behavior and denies new extraction admission.
    # A positive rate is an explicit TaffyBop rule, never a provider price.
    extraction_credits_per_run: Rate | None = None
    max_pending_jobs: Annotated[int, Field(strict=True, ge=1, le=100)]
    max_admissions_per_minute: Annotated[int, Field(strict=True, ge=1, le=1000)]
    max_pages_per_document: Annotated[int, Field(strict=True, ge=1, le=10)] = 10


def _principal(owner: str) -> str:
    if not isinstance(owner, str) or not 1 <= len(owner) <= 200 or not owner.isprintable():
        raise ValueError("Invalid server principal")
    return owner


def register_plan(database: Database, plan: QuotaPlan) -> None:
    plan = QuotaPlan.model_validate(plan.model_dump(mode="json"))
    payload = plan.model_dump(mode="json", exclude_none=True)
    with database.connect() as conn:
        conn.execute("""INSERT INTO product.quota_plans(plan_id,version,payload)
            VALUES (%s,%s,%s) ON CONFLICT DO NOTHING""", (plan.plan_id, plan.version, Jsonb(payload)))
        existing = conn.execute("SELECT payload FROM product.quota_plans WHERE plan_id=%s AND version=%s",
                                (plan.plan_id, plan.version)).fetchone()
        if existing["payload"] != payload:
            raise QuotaError("plan_version_conflict", "This plan version already has different rules.")


def assign_plan(database: Database, owner: str, plan_id: str, version: int) -> None:
    """Assign an existing immutable plan; reassignment never resets its grants."""
    owner = _principal(owner)
    with database.connect() as conn:
        if conn.execute("SELECT 1 FROM product.quota_plans WHERE plan_id=%s AND version=%s",
                        (plan_id, version)).fetchone() is None:
            raise QuotaError("plan_not_found", "The configured plan does not exist.")
        conn.execute("INSERT INTO product.owners(owner_key) VALUES (%s) ON CONFLICT DO NOTHING", (owner,))
        conn.execute("SELECT 1 FROM product.owners WHERE owner_key=%s FOR UPDATE", (owner,))
        conn.execute("""INSERT INTO product.owner_quota_plans(owner_key,plan_id,plan_version)
            VALUES (%s,%s,%s) ON CONFLICT(owner_key) DO UPDATE SET
            plan_id=excluded.plan_id,plan_version=excluded.plan_version,
            assigned_at=CASE WHEN (owner_quota_plans.plan_id,owner_quota_plans.plan_version)
                IS DISTINCT FROM (excluded.plan_id,excluded.plan_version)
                THEN clock_timestamp() ELSE owner_quota_plans.assigned_at END""", (owner, plan_id, version))


def period_bounds(period: str, now: datetime) -> tuple[datetime, datetime | None]:
    """UTC calendar windows; nonrenewing grants have a permanent stable key."""
    if now.tzinfo is None:
        raise ValueError("An aware timestamp is required")
    now = now.astimezone(timezone.utc)
    if period == "nonrenewing":
        return datetime(1970, 1, 1, tzinfo=timezone.utc), None
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "daily":
        return start, start + timedelta(days=1)
    if period == "monthly":
        start = start.replace(day=1)
        end = (start.replace(year=start.year + 1, month=1) if start.month == 12
               else start.replace(month=start.month + 1))
        return start, end
    raise ValueError("Unsupported quota period")


def _current(conn, owner: str):
    # PostgreSQL time owns admission; client time cannot choose/reset a grant.
    conn.execute("SELECT 1 FROM product.owners WHERE owner_key=%s FOR UPDATE", (owner,))
    row = conn.execute("""SELECT p.payload FROM product.owner_quota_plans a JOIN product.quota_plans p
        ON (p.plan_id,p.version)=(a.plan_id,a.plan_version) WHERE a.owner_key=%s""", (owner,)).fetchone()
    if row is None:
        return None, None
    plan = QuotaPlan.model_validate(row["payload"])
    now = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
    start, end = period_bounds(plan.period, now)
    conn.execute("""INSERT INTO product.quota_grants(id,owner_key,plan_id,plan_version,period_start,period_end,credits)
        VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(owner_key,plan_id,plan_version,period_start) DO NOTHING""",
        (uuid4(), owner, plan.plan_id, plan.version, start, end, plan.credit_limit))
    grant = conn.execute("""SELECT * FROM product.quota_grants
        WHERE owner_key=%s AND plan_id=%s AND plan_version=%s AND period_start=%s""",
        (owner, plan.plan_id, plan.version, start)).fetchone()
    return plan, grant


def _totals(conn, owner, grant_id):
    return conn.execute("""SELECT
        coalesce(sum(r.credits) FILTER (WHERE r.grant_id=%s AND r.outcome IS NULL),0) AS reserved,
        coalesce(sum(r.credits) FILTER (WHERE r.grant_id=%s AND r.outcome='charged'),0) AS charged,
        coalesce(sum(r.credits) FILTER (WHERE r.outcome IS NULL),0) AS outstanding_reserved,
        count(*) FILTER (WHERE r.outcome IS NULL) AS pending_jobs,
        count(*) FILTER (WHERE r.created_at > clock_timestamp() - interval '1 minute') AS recent_admissions
        FROM product.customer_credit_entries r
        WHERE r.owner_key=%s""", (grant_id, grant_id, owner)).fetchone()


def reserve_parse(conn, owner: str, job: Job, document_page_count: int) -> None:
    """Called after a NEW job insert in the same transaction; never after commit."""
    plan, grant = _current(conn, owner)
    if plan is None:
        raise QuotaError("plan_required", "A customer allowance must be assigned before running a job.")
    if job.settings.mode not in plan.credits_per_page:
        raise QuotaError("mode_unavailable", "This parsing mode is not included in your allowance.")
    if document_page_count > plan.max_pages_per_document:
        raise QuotaError("plan_page_limit", "This document exceeds your plan's page limit.")
    totals = _totals(conn, owner, grant["id"])
    if totals["pending_jobs"] >= plan.max_pending_jobs:
        raise QuotaError("queue_limit", "Your pending job limit has been reached.")
    if totals["recent_admissions"] >= plan.max_admissions_per_minute:
        raise QuotaError("admission_rate_limit", "Your job admission rate has been reached. Try again shortly.")
    credits = conn.execute("SELECT %s::numeric * %s::numeric AS value",
                           (document_page_count, plan.credits_per_page[job.settings.mode])).fetchone()["value"]
    fits = conn.execute("SELECT %s::numeric + %s::numeric + %s::numeric <= %s::numeric AS fits",
                        (credits, totals["reserved"], totals["charged"], grant["credits"])).fetchone()["fits"]
    if not fits:
        raise QuotaError("quota_exhausted", "Your remaining customer credits cannot cover this job.")
    conn.execute("""INSERT INTO product.quota_reservations(job_id,owner_key,document_id,grant_id,pages,credits)
        VALUES (%s,%s,%s,%s,%s,%s)""", (job.id, owner, job.document_id, grant["id"], document_page_count, credits))


def settle_parse(conn, job: Job) -> None:
    """Atomic terminal settlement; unknown/running/cancel-requested stay reserved."""
    if job.status not in {"succeeded", "failed", "cancelled"}:
        return
    row = conn.execute("SELECT owner_key FROM product.quota_reservations WHERE job_id=%s", (job.id,)).fetchone()
    if row is None:
        return  # Historical fixture/test jobs predate customer quotas.
    conn.execute("SELECT 1 FROM product.owners WHERE owner_key=%s FOR UPDATE", (row["owner_key"],))
    outcome = "charged" if job.status == "succeeded" else "released"
    conn.execute("""INSERT INTO product.quota_settlements(job_id,outcome,reason)
        VALUES (%s,%s,%s) ON CONFLICT(job_id) DO NOTHING""", (job.id, outcome, job.status))
    existing = conn.execute("SELECT outcome,reason FROM product.quota_settlements WHERE job_id=%s", (job.id,)).fetchone()
    if existing != {"outcome": outcome, "reason": job.status}:
        raise QuotaError("settlement_conflict", "This job already has a different customer settlement.")


def reserve_extraction(conn, owner: str, run) -> None:
    """New extraction intent and debit commit together, using the shared grant."""
    plan, grant = _current(conn, owner)
    if plan is None:
        raise QuotaError("plan_required", "A customer allowance must be assigned before running a job.")
    if plan.extraction_credits_per_run is None:
        raise QuotaError("extraction_not_in_plan", "An extraction credit rule must be assigned before running extraction.")
    totals = _totals(conn, owner, grant["id"])
    if totals["pending_jobs"] >= plan.max_pending_jobs:
        raise QuotaError("queue_limit", "Your pending job limit has been reached.")
    if totals["recent_admissions"] >= plan.max_admissions_per_minute:
        raise QuotaError("admission_rate_limit", "Your job admission rate has been reached. Try again shortly.")
    fits = conn.execute("SELECT %s::numeric + %s::numeric + %s::numeric <= %s::numeric AS fits",
        (plan.extraction_credits_per_run, totals["reserved"], totals["charged"], grant["credits"])).fetchone()["fits"]
    if not fits:
        raise QuotaError("quota_exhausted", "Your remaining customer credits cannot cover this job.")
    conn.execute("""INSERT INTO product.extraction_credit_reservations(run_id,owner_key,document_id,grant_id,credits)
        VALUES (%s,%s,%s,%s,%s)""", (run.id, owner, run.document_id, grant["id"], plan.extraction_credits_per_run))


def usage_summary(database: Database, owner: str) -> dict:
    owner = _principal(owner)
    with database.connect() as conn:
        plan, grant = _current(conn, owner)
        totals = _totals(conn, owner, grant["id"] if grant else None)
        granted = grant["credits"] if grant else Decimal(0)
        available = conn.execute("SELECT %s::numeric - %s::numeric - %s::numeric AS value",
                                 (granted, totals["reserved"], totals["charged"])).fetchone()["value"]
    return {"schema_version": "2.0", "unit": "taffybop_credits", "configured": plan is not None,
            "plan": plan.model_dump(mode="json") if plan else None,
            "period_start": grant["period_start"].astimezone(timezone.utc).isoformat() if grant else None,
            "period_end": grant["period_end"].astimezone(timezone.utc).isoformat() if grant and grant["period_end"] else None,
            "granted": str(granted), "reserved": str(totals["reserved"]), "charged": str(totals["charged"]),
            "available": str(available),
            "outstanding_reserved": str(totals["outstanding_reserved"]), "pending_jobs": totals["pending_jobs"],
            "recent_admissions": totals["recent_admissions"],
            "admissions_remaining": max(0, plan.max_admissions_per_minute - totals["recent_admissions"]) if plan else 0}


def provider_usage_summary(database: Database) -> dict:
    """Privileged app-wide observation; never a customer balance or bill cap."""
    with database.connect() as conn:
        row = conn.execute("""SELECT count(*) AS jobs,
            coalesce(sum((payload->'usage'->>'estimated_credits')::numeric),0) AS estimated_credits,
            coalesce(sum((payload->'usage'->>'actual_credits')::numeric),0) AS observed_credits,
            count(*) FILTER (WHERE payload->'usage'->>'actual_credits' IS NULL) AS unobserved_jobs
            FROM product.jobs j WHERE NOT EXISTS
                (SELECT 1 FROM product.test_allowance_reservations t WHERE t.job_id=j.id)""").fetchone()
    return {key: str(value) if isinstance(value, Decimal) else value for key, value in row.items()}
