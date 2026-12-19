"""Finite parse qualification, conditional on independently reviewed authority.

This records an operator attestation and evidence hashes; it does not prove a
provider billing guarantee. Local reservations bound admitted requests, never
the provider invoice. The current account has no qualifying authorization.
No registration, credential access or provider request happens on import.
"""

from datetime import timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, StringConstraints, TypeAdapter, field_validator, model_validator
from psycopg.types.json import Jsonb

from app.product.contracts import Contract, Job, ParseSettings
from app.product.provider_config import PRICE_VERSION, estimate_base_credits


Reference = Annotated[str, StringConstraints(strict=True, min_length=8, max_length=200)]
Digest = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")]
Credits = Annotated[Decimal, Field(gt=0, le=100, max_digits=12, decimal_places=6, allow_inf_nan=False)]
ZeroPaid = Annotated[Decimal, Field(ge=0, le=0, max_digits=7, decimal_places=6, allow_inf_nan=False)]
UsageValue = Annotated[Decimal, Field(gt=0, le=Decimal("0.15"), max_digits=7, decimal_places=6, allow_inf_nan=False)]
NOMINAL_USD_PER_CREDIT = Decimal("0.0015")  # historical qualification valuation, not an invoice guarantee
ATTESTATION = (
    "I independently verified explicit user authorization and provider-enforced cumulative credit and zero-paid-charge "
    "ceilings covering concurrent, in-flight, delayed and retained-storage charges for this exact account and scope. "
    "Application estimates and local reservations are not proof of these billing assurances."
)
FREE_CREDIT_POLICY = "app-reserved-free-credits-zero-paid/v1"
ACCOUNT_OBSERVATION_MAX_AGE = timedelta(minutes=60)
FREE_CREDIT_ATTESTATION = (
    "I independently verified explicit user authorization accepting this finite application-reservation policy and "
    "estimated-credit overshoot for the exact account, credential, jobs and settings. I verified a recent free/prepaid "
    "credit balance covering the application reservation budget, no payment method, auto-reload disabled and "
    "pause-on-exhaustion enabled. The user accepts that these reservations are not a provider-enforced final-credit "
    "ceiling and final credits may exceed them. Paid-charge authorization remains zero; no paid upgrade, top-up, "
    "additional job or automatic resubmission is authorized."
)
ONE_PDF_FREE_CREDIT_POLICY = "app-reserved-one-pdf-five-pages-zero-paid/v1"
ONE_PDF_FREE_CREDIT_ATTESTATION = (
    FREE_CREDIT_ATTESTATION
    + " This separate authorization covers exactly one source-hash-bound PDF job of at most five pages."
)


class QualificationError(ValueError):
    def __init__(self):
        super().__init__("Parse qualification authorization is missing, conflicting, exhausted or outside its approved scope.")


class _ParseQualificationScope(Contract):
    id: UUID
    provider: Literal["llamaparse"] = "llamaparse"
    owner_key: Reference
    account_reference: Reference
    credential_sha256: Digest
    job_ids: Annotated[tuple[UUID, ...], Field(min_length=1, max_length=100)]
    settings: ParseSettings
    max_jobs: Annotated[int, Field(strict=True, ge=1, le=100)]
    max_pages: Annotated[int, Field(strict=True, ge=1, le=1000)]
    credit_ceiling: Credits
    usage_value_ceiling_usd: UsageValue
    paid_charge_ceiling_usd: ZeroPaid
    per_job_credit_reservation: Credits
    per_job_usage_value_reservation_usd: UsageValue
    per_job_paid_charge_reservation_usd: ZeroPaid
    price_version: Literal[PRICE_VERSION] = PRICE_VERSION
    usage_value_basis: Literal["historical-qualification-100-credits-equals-0.15-usd"] = "historical-qualification-100-credits-equals-0.15-usd"
    approved_at: AwareDatetime
    expires_at: AwareDatetime
    authorization_reference: Reference
    authorization_evidence_sha256: Digest
    operator_reference: Reference

    @field_validator("approved_at", "expires_at")
    @classmethod
    def utc(cls, value):
        return value.astimezone(timezone.utc)

    @field_validator("owner_key", "account_reference", "authorization_reference", "operator_reference")
    @classmethod
    def printable(cls, value):
        if not value.strip() or not value.isprintable():
            raise ValueError("Qualification references must be printable")
        return value

    @model_validator(mode="after")
    def bounded(self) -> Self:
        if (len(set(self.job_ids)) != len(self.job_ids)
                or self.expires_at <= self.approved_at or self.expires_at - self.approved_at > timedelta(days=7)
                or self.per_job_credit_reservation > self.credit_ceiling
                or self.per_job_credit_reservation < estimate_base_credits(self.settings, self.settings.max_pages)
                or self.per_job_usage_value_reservation_usd < self.per_job_credit_reservation * NOMINAL_USD_PER_CREDIT
                or self.per_job_usage_value_reservation_usd > self.usage_value_ceiling_usd
                or self.settings.max_pages > self.max_pages):
            raise ValueError("Qualification scope and expiry must be finite and consistent")
        return self


class ParseQualificationAuthorization(_ParseQualificationScope):
    """Original hard-bound policy. Omitted policy still selects only this model."""

    policy: Literal["hard-cumulative-100-credits-zero-paid/v1"] = "hard-cumulative-100-credits-zero-paid/v1"
    billing_assurance_reference: Reference
    billing_assurance_evidence_sha256: Digest
    recorded_operator_attestation: Literal[ATTESTATION]

    @field_validator("billing_assurance_reference")
    @classmethod
    def printable_billing_reference(cls, value):
        return cls.printable(value)


class FreeCreditParseQualificationAuthorization(_ParseQualificationScope):
    """Explicit two-page smoke policy; app reservations are not final bills.

    Preparing this model is not activation. Exact user risk acceptance and
    account evidence must be independently reviewed and registered separately.
    """

    policy: Literal[FREE_CREDIT_POLICY]
    job_ids: Annotated[tuple[UUID, ...], Field(min_length=1, max_length=2)]
    max_jobs: Annotated[int, Field(strict=True, ge=1, le=2)]
    max_pages: Annotated[int, Field(strict=True, ge=1, le=2)]
    account_observed_at: AwareDatetime
    initial_free_credit_balance: Annotated[Decimal, Field(ge=0, le=10**12, max_digits=19, decimal_places=6, allow_inf_nan=False)]
    free_or_prepaid_account_verified: Annotated[bool, Field(strict=True)]
    no_payment_method_verified: Annotated[bool, Field(strict=True)]
    auto_reload_disabled_verified: Annotated[bool, Field(strict=True)]
    pause_on_exhaustion_verified: Annotated[bool, Field(strict=True)]
    user_accepted_estimate_overshoot: Annotated[bool, Field(strict=True)]
    account_condition_reference: Reference
    account_condition_evidence_sha256: Digest
    recorded_operator_attestation: Literal[FREE_CREDIT_ATTESTATION]

    @field_validator("account_condition_reference")
    @classmethod
    def printable_account_reference(cls, value):
        return cls.printable(value)

    @field_validator("account_observed_at")
    @classmethod
    def account_utc(cls, value):
        return value.astimezone(timezone.utc)

    @field_validator("free_or_prepaid_account_verified", "no_payment_method_verified", "auto_reload_disabled_verified",
                     "pause_on_exhaustion_verified", "user_accepted_estimate_overshoot")
    @classmethod
    def affirmative(cls, value):
        if value is not True:
            raise ValueError("Explicit verified account conditions and user risk acceptance are required")
        return value

    @model_validator(mode="after")
    def bounded_free_credit_smoke(self) -> Self:
        if (self.settings != ParseSettings(mode="cost_effective", requested_version="2026-09-28", max_pages=1)
                or self.max_jobs != len(self.job_ids) or self.max_pages != self.max_jobs
                or not timedelta(0) <= self.approved_at - self.account_observed_at <= ACCOUNT_OBSERVATION_MAX_AGE
                or self.initial_free_credit_balance < self.credit_ceiling
                or self.per_job_credit_reservation * self.max_jobs > self.credit_ceiling
                or self.per_job_usage_value_reservation_usd * self.max_jobs > self.usage_value_ceiling_usd):
            raise ValueError("Free-credit qualification requires a recent funded one- or two-page exact smoke scope")
        return self


class OnePdfFreeCreditParseQualificationAuthorization(FreeCreditParseQualificationAuthorization):
    """Separate one-PDF policy, retaining the verified free-account conditions.

    Only this policy replaces the inherited smoke-test shape validator. The
    original policy still admits at most two one-page jobs. Neither policy
    treats an application reservation as a provider-enforced billing ceiling.
    """

    policy: Literal[ONE_PDF_FREE_CREDIT_POLICY]
    job_ids: Annotated[tuple[UUID, ...], Field(min_length=1, max_length=1)]
    max_jobs: Annotated[int, Field(strict=True, ge=1, le=1)]
    max_pages: Annotated[int, Field(strict=True, ge=1, le=5)]
    source_sha256: Digest
    recorded_operator_attestation: Literal[ONE_PDF_FREE_CREDIT_ATTESTATION]

    @model_validator(mode="after")
    def bounded_free_credit_smoke(self) -> Self:
        # Override only the inherited old-policy shape; keep the same account
        # freshness, explicit account flags, funding and zero-paid requirements.
        if (self.settings.mode != "cost_effective" or self.settings.requested_version != "2026-09-28"
                or self.max_pages != self.settings.max_pages
                or not timedelta(0) <= self.approved_at - self.account_observed_at <= ACCOUNT_OBSERVATION_MAX_AGE
                or self.initial_free_credit_balance < self.credit_ceiling):
            raise ValueError("One-PDF free-credit qualification requires a recent funded exact one-job scope of at most five pages")
        return self


STANDING_FREE_CREDIT_POLICY = "standing-free-account-exact-job/v1"
STANDING_FREE_CREDIT_ATTESTATION = (
    "This exact user-requested job derives from the registered standing free-account policy. "
    "The original account observation is retained without claiming a new observation. "
    "Shared reservations and prepaid exhaustion control admission; estimates are not an invoice ceiling. "
    "No purchase, recharge or automatic resubmission is authorized."
)


class StandingFreeCreditParseAuthorization(_ParseQualificationScope):
    """One immutable job derived from a separately registered account policy."""
    policy: Literal[STANDING_FREE_CREDIT_POLICY]
    operational_policy_id: UUID
    job_ids: Annotated[tuple[UUID, ...], Field(min_length=1, max_length=1)]
    max_jobs: Literal[1] = 1
    source_sha256: Digest
    account_observed_at: AwareDatetime
    account_condition_reference: Reference
    account_condition_evidence_sha256: Digest
    recorded_operator_attestation: Literal[STANDING_FREE_CREDIT_ATTESTATION]
    # Absent on historical authorities; omission preserves their exact manifest.
    # New operational jobs bind the documented v2 top-level cache bypass before
    # reserving credits or constructing a transport.
    disable_cache: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("disable_cache", mode="before")
    @classmethod
    def explicit_cache_bypass(cls, value):
        if value is not None and value is not True:
            raise ValueError("Operational cache bypass must be explicitly true")
        return value

    @model_validator(mode="after")
    def exact_operational_job(self) -> Self:
        if (self.settings.mode != "cost_effective" or self.settings.requested_version != "2026-09-28"
                or self.max_pages != self.settings.max_pages or self.account_observed_at > self.approved_at
                or self.credit_ceiling != self.per_job_credit_reservation
                or self.usage_value_ceiling_usd != self.per_job_usage_value_reservation_usd):
            raise ValueError("Operational authorization must bind one exact job and its original account evidence")
        return self


def _standing_policy(conn, authorization, *, registration=False, synthetic_for_mock=False):
    from app.product.operational_policy import get_operational_policy
    policy = get_operational_policy(conn, authorization.operational_policy_id,
        provider="llamaparse", credential_sha256=authorization.credential_sha256,
        synthetic_for_mock=registration or synthetic_for_mock)
    if (policy.account_reference != authorization.account_reference
            or policy.observed_at != authorization.account_observed_at
            or policy.account_evidence_sha256 != authorization.account_condition_evidence_sha256
            or authorization.approved_at < policy.approved_at or authorization.expires_at > policy.valid_until):
        raise QualificationError()
    return policy


QualificationAuthorization = (ParseQualificationAuthorization | FreeCreditParseQualificationAuthorization
                              | OnePdfFreeCreditParseQualificationAuthorization | StandingFreeCreditParseAuthorization)
_AUTHORIZATION_ADAPTER = TypeAdapter(QualificationAuthorization)


def validated_qualification(value):
    return _AUTHORIZATION_ADAPTER.validate_python(value.model_dump(mode="json"))


def qualification_from_json(value):
    """Missing policy retains the strict old policy; new policy must be explicit."""
    return _AUTHORIZATION_ADAPTER.validate_json(value)


def _account_evidence_current(authorization, now):
    return (not isinstance(authorization, FreeCreditParseQualificationAuthorization)
            or timedelta(0) <= now - authorization.account_observed_at <= ACCOUNT_OBSERVATION_MAX_AGE)


def _manifest(value):
    payload = value.model_dump(mode="json")
    digest = sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return payload, digest


def registered_qualification(conn, authorization):
    payload, digest = _manifest(authorization)
    row = conn.execute("SELECT * FROM product.parse_qualifications WHERE id=%s", (authorization.id,)).fetchone()
    if row is None or row["manifest_sha256"] != digest or row["payload"] != payload:
        raise QualificationError()
    return row


def register_parse_qualification(database, authorization, *, authorization_evidence: bytes,
                                 billing_evidence: bytes | None = None, account_evidence: bytes | None = None):
    """Privileged operator registration; evidence truth remains independently reviewed.

    Neither a matching hash nor the attestation is a technical proof that a
    provider will honor these ceilings. Do not import an unreviewed proposal.
    """
    authorization = validated_qualification(authorization)
    if isinstance(authorization, (FreeCreditParseQualificationAuthorization, StandingFreeCreditParseAuthorization)):
        if billing_evidence is not None:
            raise QualificationError()
        support, support_hash = account_evidence, authorization.account_condition_evidence_sha256
    else:
        if account_evidence is not None:
            raise QualificationError()
        support, support_hash = billing_evidence, authorization.billing_assurance_evidence_sha256
    for data, expected in ((authorization_evidence, authorization.authorization_evidence_sha256),
                           (support, support_hash)):
        if not isinstance(data, bytes) or not 1 <= len(data) <= 2 * 1024 * 1024 or sha256(data).hexdigest() != expected:
            raise QualificationError()
    payload, digest = _manifest(authorization)
    with database.connect() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(729041, 103)")
        now = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
        if not _account_evidence_current(authorization, now):
            raise QualificationError()
        if isinstance(authorization, StandingFreeCreditParseAuthorization):
            _standing_policy(conn, authorization, registration=True)
        existing = conn.execute("SELECT id FROM product.parse_qualifications WHERE id=%s", (authorization.id,)).fetchone()
        if existing:
            registered_qualification(conn, authorization)
            return
        if not authorization.approved_at <= now < authorization.expires_at:
            raise QualificationError()
        # Repackaging the same approval must not replenish its finite budget.
        if conn.execute("SELECT 1 FROM product.parse_qualifications WHERE authorization_reference=%s OR authorization_evidence_sha256=%s",
                        (authorization.authorization_reference, authorization.authorization_evidence_sha256)).fetchone():
            raise QualificationError()
        rows = conn.execute("""SELECT j.id,j.payload,d.page_count,a.sha256 AS source_sha256,a.media_type AS source_media_type
            FROM product.jobs j JOIN product.documents d ON d.id=j.document_id
            JOIN product.artifacts a ON (a.owner_key,a.id)=(d.owner_key,d.source_artifact_id)
            WHERE j.id=ANY(%s) AND j.owner_key=%s AND d.state='active'
              AND (d.expires_at IS NULL OR d.expires_at>clock_timestamp())
              AND EXISTS (SELECT 1 FROM product.quota_reservations q WHERE q.job_id=j.id)
              AND NOT EXISTS (SELECT 1 FROM product.worker_executions e WHERE e.job_id=j.id)""",
            (list(authorization.job_ids), authorization.owner_key)).fetchall()
        if len(rows) != len(authorization.job_ids) or any(
                row["payload"]["status"] != "queued" or row["payload"]["settings"] != payload["settings"] for row in rows):
            raise QualificationError()
        if isinstance(authorization, (OnePdfFreeCreditParseQualificationAuthorization, StandingFreeCreditParseAuthorization)) and any(
                (isinstance(authorization, OnePdfFreeCreditParseQualificationAuthorization) and row["source_media_type"] != "application/pdf")
                or row["source_sha256"] != authorization.source_sha256
                or row["page_count"] > authorization.max_pages for row in rows):
            raise QualificationError()
        conn.execute("""INSERT INTO product.parse_qualifications
            (id,manifest_sha256,authorization_reference,authorization_evidence_sha256,payload)
            VALUES (%s,%s,%s,%s,%s)""",
            (authorization.id, digest, authorization.authorization_reference,
             authorization.authorization_evidence_sha256, Jsonb(payload)))


def reserve_parse_qualification(conn, authorization, job: Job, owner, *, synthetic_for_mock=False):
    registered_qualification(conn, authorization)
    if owner != authorization.owner_key or job.id not in authorization.job_ids or job.settings != authorization.settings:
        raise QualificationError()
    if conn.execute("SELECT 1 FROM product.parse_qualification_reservations WHERE job_id=%s", (job.id,)).fetchone():
        raise QualificationError()
    # Contradictory observed usage invalidates the asserted bound for further
    # submissions. Missing/lower usage never refunds these reservations.
    if conn.execute("""SELECT 1 FROM product.parse_qualification_reservations r JOIN product.jobs j ON j.id=r.job_id
        WHERE r.qualification_id=%s AND (j.payload->'usage'->>'actual_credits')::numeric>r.reserved_credits LIMIT 1""",
        (authorization.id,)).fetchone():
        return False
    totals = conn.execute("""SELECT count(*) AS jobs,coalesce(sum(reserved_pages),0) AS pages,
        coalesce(sum(reserved_credits),0) AS credits,coalesce(sum(reserved_value_usd),0) AS value,coalesce(sum(reserved_paid_usd),0) AS paid
        FROM product.parse_qualification_reservations WHERE qualification_id=%s""", (authorization.id,)).fetchone()
    now = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
    if (now >= authorization.expires_at or not _account_evidence_current(authorization, now)
            or totals["jobs"] + 1 > authorization.max_jobs
            or totals["pages"] + job.settings.max_pages > authorization.max_pages
            or totals["credits"] + authorization.per_job_credit_reservation > authorization.credit_ceiling
            or totals["value"] + authorization.per_job_usage_value_reservation_usd > authorization.usage_value_ceiling_usd
            or totals["paid"] + authorization.per_job_paid_charge_reservation_usd > authorization.paid_charge_ceiling_usd):
        return False
    if isinstance(authorization, StandingFreeCreditParseAuthorization):
        from app.product.operational_policy import reserve_operational_dispatch
        _standing_policy(conn, authorization, synthetic_for_mock=synthetic_for_mock)
        settings_hash = sha256(json.dumps(job.settings.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        binding = {"job_id": str(job.id), "source_sha256": authorization.source_sha256, "settings_sha256": settings_hash}
        if authorization.disable_cache is True:
            binding["disable_cache"] = True
        request_hash = sha256(json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        reserve_operational_dispatch(conn, authorization.operational_policy_id, job.id,
            owner_key=owner, request_sha256=request_hash, source_sha256=authorization.source_sha256,
            settings_sha256=settings_hash, reserved_amount=authorization.per_job_credit_reservation,
            unit="llama_credits", synthetic_for_mock=synthetic_for_mock)
    conn.execute("""INSERT INTO product.parse_qualification_reservations
        (job_id,qualification_id,reserved_pages,reserved_credits,reserved_value_usd,reserved_paid_usd)
        VALUES (%s,%s,%s,%s,%s,%s)""", (job.id, authorization.id, job.settings.max_pages,
        authorization.per_job_credit_reservation, authorization.per_job_usage_value_reservation_usd,
        authorization.per_job_paid_charge_reservation_usd))
    return True


def qualification_summary(database, authorization):
    authorization = validated_qualification(authorization)
    with database.connect() as conn:
        registered_qualification(conn, authorization)
        totals = conn.execute("""SELECT count(*) AS reserved_jobs,coalesce(sum(reserved_pages),0) AS reserved_pages,
            coalesce(sum(reserved_credits),0) AS reserved_credits,coalesce(sum(reserved_value_usd),0) AS reserved_usage_value_usd,
            coalesce(sum(reserved_paid_usd),0) AS reserved_paid_usd
            FROM product.parse_qualification_reservations WHERE qualification_id=%s""", (authorization.id,)).fetchone()
        now = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
        unexpired = now < authorization.expires_at
    return {"qualification_id": str(authorization.id), "authorization_kind": "recorded_operator_attestation",
            "policy": authorization.policy,
            "credit_bound_kind": ("application_reservation" if isinstance(authorization, (FreeCreditParseQualificationAuthorization, StandingFreeCreditParseAuthorization))
                                  else "attested_provider_hard_ceiling"),
            "provider_final_credits_may_exceed_reservation": isinstance(authorization, (FreeCreditParseQualificationAuthorization, StandingFreeCreditParseAuthorization)),
            "account_evidence_current": _account_evidence_current(authorization, now),
            "provider_billing_guarantee_proven_by_application": False, "unexpired": unexpired, **totals}
