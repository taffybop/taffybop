"""Finite Sarvam estimate ledger, independent of customer credit accounting.

An explicit current account observation is reviewed outside this module and
bound as bytes here. A digest proves identity, not truth, free eligibility or a
provider payment guarantee. Dashboard units are never converted into INR.
The local INR estimates use the pinned public, uncached, pre-tax rates below.
Possible provider work remains reserved forever; no retry/refill is implicit.
"""

from datetime import datetime, timedelta, timezone
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
import json
from typing import Annotated, Literal, Self
from uuid import UUID

import httpx
from pydantic import AwareDatetime, Field, StringConstraints, TypeAdapter, model_validator
from psycopg.types.json import Jsonb

from app.product.contracts import Contract
from app.product.extraction_models import ExtractionSettings


PRICE_VERSION = "sarvam-public-inr-2026-11-17/1"
PRICE_VALID_UNTIL = datetime(2027, 1, 1, tzinfo=timezone.utc)
MAX_LEDGER_TOKEN_COUNT = 2_147_483_647
# https://docs.sarvam.ai/api/token-factory/models/gemma-4-31b
# https://docs.sarvam.ai/api/token-factory/models/sarvam-105b
# 105B introductory pricing is published through 2026-12-31. Expire both
# pinned schedules then, rather than silently reuse stale model prices.
RATES = {"gemma4": (Decimal("35"), Decimal("90")),
         "sarvam-105b": (Decimal("10"), Decimal("25"))}
Digest = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")]
Reference = Annotated[str, StringConstraints(strict=True, min_length=8, max_length=300)]
Amount = Annotated[str, StringConstraints(strict=True, pattern=r"^(0|[1-9][0-9]{0,8})(\.[0-9]{1,9})?$")]


class ExtractionProviderBudgetError(ValueError):
    def __init__(self, code="extraction_provider_budget_unqualified"):
        self.code = code
        super().__init__(code)


class ExtractionProviderAccountEvidence(Contract):
    """Observations, not environment flags or a provider invoice promise."""
    provider: Literal["sarvam"] = "sarvam"
    evidence_kind: Literal["live_account_observation", "synthetic_mock"]
    account_reference: Reference
    credential_sha256: Digest
    observed_at: AwareDatetime
    valid_until: AwareDatetime
    source_reference: Reference
    source_observation_sha256: Digest
    funding_observation: Literal["promotional_prepaid_access"]
    observed_balance: Amount
    observed_balance_unit: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=100)]
    observed_promotional_balance_inr: Amount | None = None
    saved_payment_method_present: Literal[False]
    automatic_recharge_enabled: Literal[False]

    @model_validator(mode="after")
    def finite_observation(self) -> Self:
        if not timedelta(0) < self.valid_until - self.observed_at <= timedelta(hours=6):
            raise ValueError("Account observations expire within six hours")
        if Decimal(self.observed_balance) <= 0:
            raise ValueError("A positive observed promotional balance is required")
        if self.observed_promotional_balance_inr is not None and Decimal(self.observed_promotional_balance_inr) <= 0:
            raise ValueError("An observed INR balance must be positive")
        return self


class StandingExtractionProviderAccountEvidence(ExtractionProviderAccountEvidence):
    """Original observation governed by a registered standing account policy."""
    evidence_kind: Literal["standing_account_policy"]
    operational_policy_id: UUID

    @model_validator(mode="after")
    def finite_observation(self) -> Self:
        if self.valid_until <= self.observed_at or Decimal(self.observed_balance) <= 0:
            raise ValueError("Standing account policy must retain a positive original observation")
        if self.observed_promotional_balance_inr is not None:
            raise ValueError("Standing dashboard credits are not converted to INR")
        return self


_ACCOUNT_EVIDENCE = TypeAdapter(ExtractionProviderAccountEvidence | StandingExtractionProviderAccountEvidence)


def _standing_account(conn, evidence, authority, *, synthetic_for_mock=False, require_active=True):
    from app.product.operational_policy import get_operational_policy
    policy = get_operational_policy(conn, evidence.operational_policy_id, provider="sarvam",
        credential_sha256=authority.credential_sha256, synthetic_for_mock=synthetic_for_mock,
        require_active=require_active, historical_at=None if require_active else authority.approved_at)
    if (evidence.account_reference != policy.account_reference or evidence.observed_at != policy.observed_at
            or evidence.valid_until != policy.valid_until
            or evidence.source_observation_sha256 != policy.account_evidence_sha256
            or Decimal(evidence.observed_balance) != Decimal(policy.observed_balance)
            or evidence.observed_balance_unit != policy.observed_balance_unit):
        raise ExtractionProviderBudgetError()
    return policy


class ExtractionProviderBudgetPolicy(Contract):
    authorization_id: UUID
    account_reference: Reference
    account_evidence_sha256: Digest
    credential_sha256: Digest
    settings: ExtractionSettings
    run_ids: Annotated[tuple[UUID, ...], Field(min_length=1, max_length=100)]
    max_calls: Annotated[int, Field(strict=True, ge=1, le=100)]
    max_input_tokens_per_call: Annotated[int, Field(strict=True, ge=1, le=262144)]
    max_output_tokens_per_call: Annotated[int, Field(strict=True, ge=256, le=4096)]
    total_estimated_cost_inr: Amount
    price_version: Literal["sarvam-public-inr-2026-11-17/1"] = PRICE_VERSION
    expires_at: AwareDatetime
    zero_paid_purchase_intent: Literal[True] = True
    limits_kind: Literal["local-inr-estimate-not-provider-invoice-bound"] = "local-inr-estimate-not-provider-invoice-bound"

    @model_validator(mode="after")
    def finite_policy(self) -> Self:
        from app.product.sarvam_extraction import _protocol
        if self.settings.provider != "sarvam":
            raise ValueError("This estimate policy is only for pinned Sarvam protocols")
        _, _, input_limit = _protocol(self.settings)
        if (len(set(self.run_ids)) != len(self.run_ids) or self.max_calls > len(self.run_ids)
                or self.max_input_tokens_per_call > input_limit
                or self.max_output_tokens_per_call != self.settings.max_output_tokens
                or self.expires_at > PRICE_VALID_UNTIL):
            raise ValueError("The estimate policy exceeds its pinned finite model scope")
        if Decimal(self.total_estimated_cost_inr) < estimated_cost_inr(
                self.settings.model, self.max_input_tokens_per_call, self.max_output_tokens_per_call):
            raise ValueError("The estimate cap cannot cover even one reservation")
        return self


def estimated_cost_inr(model, input_tokens, output_tokens):
    """Decimal pre-tax estimate at public rates, ignoring cache discounts."""
    if (model not in RATES or type(input_tokens) is not int or input_tokens < 0
            or type(output_tokens) is not int or output_tokens < 0):
        raise ExtractionProviderBudgetError("extraction_usage_unknown")
    input_rate, output_rate = RATES[model]
    return (input_tokens * input_rate + output_tokens * output_rate) / Decimal(1000000)


def _payload(value):
    payload = value.model_dump(mode="json")
    return payload, sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _serialize(conn):
    # Same ordering as the worker/transport; no new independent queue or lock domain.
    conn.execute("SELECT pg_advisory_xact_lock(729041,103)")
    conn.execute("SELECT pg_advisory_xact_lock(729041,107)")


def _evidence_bytes(value):
    if not isinstance(value, bytes) or not 1 <= len(value) <= 2 * 1024 * 1024:
        raise ExtractionProviderBudgetError()
    return value


def register_extraction_provider_budget(database, authority, policy, *, account_evidence: bytes,
                                        account_observation: bytes):
    """Register once from explicit observation bytes; never infer from a key."""
    from app.product.extraction_qualification import registered_transport, validated_authorization
    authority = validated_authorization(authority)
    policy = ExtractionProviderBudgetPolicy.model_validate(policy.model_dump(mode="json"))
    evidence_raw = _evidence_bytes(account_evidence)
    observation = _evidence_bytes(account_observation)
    try:
        evidence = _ACCOUNT_EVIDENCE.validate_json(evidence_raw)
    except ValueError:
        raise ExtractionProviderBudgetError() from None
    if (sha256(evidence_raw).hexdigest() != policy.account_evidence_sha256
            or sha256(observation).hexdigest() != evidence.source_observation_sha256
            or policy.authorization_id != authority.id or policy.settings != authority.settings
            or policy.credential_sha256 != authority.credential_sha256
            or evidence.credential_sha256 != authority.credential_sha256
            or evidence.account_reference != policy.account_reference
            or policy.expires_at > min(authority.expires_at, evidence.valid_until)):
        raise ExtractionProviderBudgetError()
    payload, digest = _payload(policy)
    with database.connect() as conn:
        _serialize(conn)
        if isinstance(evidence, StandingExtractionProviderAccountEvidence):
            _standing_account(conn, evidence, authority, synthetic_for_mock=True)
        allowance = registered_transport(conn, authority)
        if policy.run_ids != allowance.run_ids or policy.max_calls > allowance.max_attempts:
            raise ExtractionProviderBudgetError()
        existing = conn.execute("SELECT * FROM product.extraction_provider_budgets WHERE authorization_id=%s",
                                (authority.id,)).fetchone()
        if existing is not None:
            if existing["manifest_sha256"] != digest or existing["payload"] != payload or existing["account_evidence"] != evidence.model_dump(mode="json"):
                raise ExtractionProviderBudgetError("extraction_provider_budget_immutable")
            return
        now = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
        if not authority.approved_at <= now < policy.expires_at or not evidence.observed_at <= now < evidence.valid_until:
            raise ExtractionProviderBudgetError("extraction_provider_account_evidence_expired")
        if conn.execute("SELECT 1 FROM product.extraction_transport_dispatches WHERE authorization_id=%s", (authority.id,)).fetchone():
            raise ExtractionProviderBudgetError()
        conn.execute("""INSERT INTO product.extraction_provider_budgets
            (authorization_id,manifest_sha256,payload,account_evidence) VALUES(%s,%s,%s,%s)""",
            (authority.id, digest, Jsonb(payload), Jsonb(evidence.model_dump(mode="json"))))


def registered_provider_budget(conn, authority, *, synthetic_for_mock=False, require_current=True):
    row = conn.execute("SELECT * FROM product.extraction_provider_budgets WHERE authorization_id=%s", (authority.id,)).fetchone()
    if row is None:
        raise ExtractionProviderBudgetError()
    policy = ExtractionProviderBudgetPolicy.model_validate(row["payload"])
    evidence = _ACCOUNT_EVIDENCE.validate_python(row["account_evidence"])
    if (_payload(policy)[1] != row["manifest_sha256"] or policy.authorization_id != authority.id
            or policy.settings != authority.settings or policy.credential_sha256 != authority.credential_sha256
            or evidence.credential_sha256 != authority.credential_sha256
            or evidence.account_reference != policy.account_reference
            or policy.expires_at > min(authority.expires_at, evidence.valid_until)):
        raise ExtractionProviderBudgetError()
    if isinstance(evidence, StandingExtractionProviderAccountEvidence):
        _standing_account(conn, evidence, authority, synthetic_for_mock=synthetic_for_mock, require_active=require_current)
    if evidence.evidence_kind == "synthetic_mock" and not synthetic_for_mock:
        raise ExtractionProviderBudgetError("extraction_provider_synthetic_evidence")
    if require_current:
        now = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
        if not evidence.observed_at <= now < min(policy.expires_at, evidence.valid_until):
            raise ExtractionProviderBudgetError("extraction_provider_account_evidence_expired")
    return policy


def settle_provider_budget(conn, authority):
    """Record persisted outcomes; a crash leaves a blocking pending reservation.

    Recovery only accounts for an already persisted outcome or an expired lease.
    It never submits a request, releases a reservation or revives a halted scope.
    """
    _serialize(conn)
    rows = conn.execute("""SELECT r.*,e.payload,e.lease_until,clock_timestamp() AS now
        FROM product.extraction_provider_reservations r JOIN product.extractions e ON e.id=r.run_id
        LEFT JOIN product.extraction_provider_outcomes o ON o.run_id=r.run_id
        WHERE r.authorization_id=%s AND o.run_id IS NULL""", (authority.id,)).fetchall()
    for row in rows:
        run = row["payload"]
        status = run["status"]
        if status == "extracting" and row["lease_until"] is not None and row["lease_until"] > row["now"]:
            continue
        if status not in {"succeeded", "needs_review", "failed", "submission_unknown"}:
            status = "submission_unknown"
        usage = run.get("usage") or {}
        prompt, completion = usage.get("input_tokens"), usage.get("output_tokens")
        valid_tokens = (type(prompt) is int and prompt > 0 and type(completion) is int and completion > 0)
        estimate, halt = None, None
        if status == "submission_unknown":
            halt = "extraction_submission_unknown"
        elif status == "failed":
            halt = (run.get("issues") or ["extraction_provider_failed"])[0]
        elif not valid_tokens:
            halt = "extraction_usage_unknown"
        elif run.get("provider_model") != authority.settings.model:
            halt = "extraction_unexpected_model"
        elif prompt > row["input_token_limit"] or completion > row["output_token_limit"]:
            halt = "extraction_usage_limit"
        if valid_tokens and (prompt > row["input_token_limit"] or completion > row["output_token_limit"]):
            halt = "extraction_usage_limit"
        if (valid_tokens and max(prompt, completion) <= MAX_LEDGER_TOKEN_COUNT
                and run.get("provider_model") == authority.settings.model
                and usage.get("estimate_price_version") == PRICE_VERSION):
            estimate = estimated_cost_inr(authority.settings.model, prompt, completion)
            if estimate > row["reserved_estimated_cost_inr"]:
                halt = "extraction_usage_limit"
        elif halt is None:
            halt = "extraction_usage_unknown"
        conn.execute("""INSERT INTO product.extraction_provider_outcomes
            (run_id,result_status,input_tokens,output_tokens,actual_estimated_cost_inr,halt_reason)
            VALUES(%s,%s,%s,%s,%s,%s)""", (row["run_id"], status,
                prompt if type(prompt) is int and 0 <= prompt <= MAX_LEDGER_TOKEN_COUNT else None,
                completion if type(completion) is int and 0 <= completion <= MAX_LEDGER_TOKEN_COUNT else None, estimate, halt))

    evidence_row = conn.execute("SELECT account_evidence FROM product.extraction_provider_budgets WHERE authorization_id=%s",
                                (authority.id,)).fetchone()
    if evidence_row and evidence_row["account_evidence"].get("evidence_kind") == "standing_account_policy":
        from app.product.operational_policy import settle_operational_dispatch
        operational_id = UUID(evidence_row["account_evidence"]["operational_policy_id"])
        completed = conn.execute("""SELECT o.* FROM product.extraction_provider_outcomes o
            JOIN product.extraction_provider_reservations r ON r.run_id=o.run_id
            WHERE r.authorization_id=%s""", (authority.id,)).fetchall()
        for result in completed:
            state = ("succeeded" if result["result_status"] in {"succeeded", "needs_review"} and not result["halt_reason"]
                     else "unknown" if result["actual_estimated_cost_inr"] is None else "failed")
            previous = conn.execute("SELECT reason FROM product.operational_provider_outcomes WHERE operation_id=%s",
                                    (result["run_id"],)).fetchone()
            # Existing immutable outcomes retain their original classification.
            # New over-token observations halt even below the INR reservation.
            reason = (previous["reason"] if previous else "provider_usage_exceeded_reservation"
                      if result["halt_reason"] == "extraction_usage_limit" else result["halt_reason"])
            settle_operational_dispatch(conn, operational_id, result["run_id"], status=state,
                actual_amount=result["actual_estimated_cost_inr"], reason=reason)


def provider_budget_ready(conn, authority, *, synthetic_for_mock=False):
    _serialize(conn)
    policy = registered_provider_budget(conn, authority, synthetic_for_mock=synthetic_for_mock)
    settle_provider_budget(conn, authority)
    row = conn.execute("""SELECT count(*) AS calls,coalesce(sum(r.reserved_estimated_cost_inr),0) AS reserved,
        count(*) FILTER(WHERE o.run_id IS NULL OR o.halt_reason IS NOT NULL) AS blocked
        FROM product.extraction_provider_reservations r LEFT JOIN product.extraction_provider_outcomes o ON o.run_id=r.run_id
        WHERE r.authorization_id=%s""", (authority.id,)).fetchone()
    next_cost = estimated_cost_inr(policy.settings.model, policy.max_input_tokens_per_call, policy.max_output_tokens_per_call)
    return (row["blocked"] == 0 and row["calls"] < policy.max_calls
            and row["reserved"] + next_cost <= Decimal(policy.total_estimated_cost_inr))


def validate_reserved_observation(database, authority, run_id, observation):
    """The finite policy can be smaller than the model's general token ceiling."""
    if observation.error and observation.usage.estimate_price_version is None:
        return observation
    with database.connect() as conn:
        row = conn.execute("""SELECT input_token_limit,output_token_limit
            FROM product.extraction_provider_reservations WHERE authorization_id=%s AND run_id=%s""",
            (authority.id, run_id)).fetchone()
    if row is None:
        return replace(observation, output=None, error="extraction_provider_budget_unqualified")
    prompt, completion = observation.usage.input_tokens, observation.usage.output_tokens
    if prompt is None or completion is None or prompt <= 0 or completion <= 0:
        return replace(observation, output=None, error="extraction_usage_unknown")
    if prompt > row["input_token_limit"] or completion > row["output_token_limit"]:
        return replace(observation, output=None, error="extraction_usage_limit")
    return observation


def _reserve_provider_dispatch(conn, authority, claim, request, fingerprint, *, synthetic_for_mock=False):
    """Same transaction as immutable transport intent; committed before POST."""
    from app.product.sarvam_extraction import TOKEN_FRAMING_GUARD
    if not provider_budget_ready(conn, authority, synthetic_for_mock=synthetic_for_mock):
        raise ExtractionProviderBudgetError("extraction_provider_budget_stopped")
    policy = registered_provider_budget(conn, authority, synthetic_for_mock=synthetic_for_mock)
    # Serialized text bytes plus framing are a conservative local estimate, not
    # a claim to reproduce the provider's tokenizer. Full scope caps stay fixed.
    wire = httpx.Request("POST", authority.base_url + "/chat/completions", json=request).content
    if (claim.run.id not in policy.run_ids or claim.run.settings != policy.settings
            or len(wire) + TOKEN_FRAMING_GUARD > policy.max_input_tokens_per_call
            or request.get("max_tokens") != policy.max_output_tokens_per_call):
        raise ExtractionProviderBudgetError("extraction_provider_request_over_budget")
    evidence_row = conn.execute("SELECT account_evidence FROM product.extraction_provider_budgets WHERE authorization_id=%s",
                                (authority.id,)).fetchone()
    evidence = _ACCOUNT_EVIDENCE.validate_python(evidence_row["account_evidence"])
    if isinstance(evidence, StandingExtractionProviderAccountEvidence):
        from app.product.operational_policy import reserve_operational_dispatch
        source = conn.execute("""SELECT a.sha256 FROM product.extractions e JOIN product.documents d
            ON (d.owner_key,d.id)=(e.owner_key,e.document_id) JOIN product.artifacts a
            ON (a.owner_key,a.id)=(d.owner_key,d.source_artifact_id) WHERE e.id=%s AND e.owner_key=%s""",
            (claim.run.id, claim.owner)).fetchone()
        if source is None:
            raise ExtractionProviderBudgetError()
        reserve_operational_dispatch(conn, evidence.operational_policy_id, claim.run.id,
            owner_key=claim.owner, request_sha256=fingerprint, source_sha256=source["sha256"],
            settings_sha256=_payload(policy.settings)[1],
            reserved_amount=estimated_cost_inr(policy.settings.model, policy.max_input_tokens_per_call, policy.max_output_tokens_per_call),
            unit="inr_estimate", synthetic_for_mock=synthetic_for_mock)
    conn.execute("""INSERT INTO product.extraction_provider_reservations
        (run_id,authorization_id,claim_token,request_sha256,input_token_limit,output_token_limit,reserved_estimated_cost_inr)
        VALUES(%s,%s,%s,%s,%s,%s,%s)""", (claim.run.id, authority.id, claim.token, fingerprint,
            policy.max_input_tokens_per_call, policy.max_output_tokens_per_call,
            estimated_cost_inr(policy.settings.model, policy.max_input_tokens_per_call, policy.max_output_tokens_per_call)))
    return policy.expires_at


def reserve_provider_dispatch(conn, authority, claim, request, fingerprint, *, synthetic_for_mock=False):
    from app.product.operational_policy import OperationalPolicyError
    try:
        return _reserve_provider_dispatch(conn, authority, claim, request, fingerprint, synthetic_for_mock=synthetic_for_mock)
    except OperationalPolicyError as exc:
        # The policy check failed before a permit/POST; this is a known local
        # rejection, never an uncertain provider submission.
        raise ExtractionProviderBudgetError(exc.code) from None


def extraction_provider_budget_summary(database, authority):
    with database.connect() as conn:
        policy = registered_provider_budget(conn, authority, synthetic_for_mock=True, require_current=False)
        row = conn.execute("""SELECT count(*) AS reserved_calls,
            coalesce(sum(r.reserved_estimated_cost_inr),0) AS reserved_estimated_cost_inr,
            sum(o.actual_estimated_cost_inr) AS actual_estimated_cost_inr,
            count(*) FILTER(WHERE o.run_id IS NULL) AS pending_calls,
            count(*) FILTER(WHERE o.run_id IS NOT NULL AND o.actual_estimated_cost_inr IS NULL) AS unknown_usage_calls
            FROM product.extraction_provider_reservations r LEFT JOIN product.extraction_provider_outcomes o ON o.run_id=r.run_id
            WHERE r.authorization_id=%s""", (authority.id,)).fetchone()
        halt = conn.execute("""SELECT o.halt_reason FROM product.extraction_provider_reservations r
            JOIN product.extraction_provider_outcomes o ON o.run_id=r.run_id
            WHERE r.authorization_id=%s AND o.halt_reason IS NOT NULL ORDER BY o.created_at LIMIT 1""", (authority.id,)).fetchone()
    return {"authorization_id": str(authority.id), "currency": "INR", "price_version": PRICE_VERSION,
            "estimate_basis": "public-uncached-rates-excluding-tax", "provider_invoice_bound_established": False,
            "total_estimated_cost_inr": policy.total_estimated_cost_inr,
            "reserved_calls": row["reserved_calls"], "reserved_estimated_cost_inr": str(row["reserved_estimated_cost_inr"]),
            "actual_estimated_cost_inr": str(row["actual_estimated_cost_inr"]) if row["actual_estimated_cost_inr"] is not None else None,
            "actual_estimated_cost_complete": row["pending_calls"] == 0 and row["unknown_usage_calls"] == 0,
            "billed_cost_inr": None, "pending_calls": row["pending_calls"], "unknown_usage_calls": row["unknown_usage_calls"],
            "halted": halt is not None, "halt_reason": halt["halt_reason"] if halt else None}
