"""Explicit standing free-account authority and a restart-safe shared ledger.

This is separate from historical finite test approvals. Evidence timestamps are
preserved, never refreshed by a worker. Llama credits and Sarvam INR estimates
are different units: the latter do not establish prepaid balance or an invoice
ceiling. No registration or reservation performs provider I/O.
"""

from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, StringConstraints, field_validator, model_validator
from psycopg.types.json import Jsonb

from app.product.contracts import Contract


APPROVED_LOCAL_HTTPS_DEADLINE = datetime(2026, 12, 19, 14, 23, 22, tzinfo=timezone.utc)
Digest = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")]
Reference = Annotated[str, StringConstraints(strict=True, min_length=8, max_length=300)]
Amount = Annotated[Decimal, Field(ge=0, le=10**12, max_digits=22, decimal_places=9, allow_inf_nan=False)]
Provider = Literal["llamaparse", "sarvam"]
Unit = Literal["llama_credits", "inr_estimate"]
HALTING_REASONS = frozenset({
    "provider_credits_exhausted", "provider_billing_required", "provider_quota_exhausted",
    "provider_unauthorized", "provider_account_changed", "provider_usage_unknown",
    "provider_dispatch_unknown", "provider_usage_exceeded_reservation", "provider_unavailable",
})
MESSAGES = {
    "operational_policy_missing": "Processing is not configured for this provider account.",
    "operational_policy_expired": "The approved local provider configuration has expired.",
    "operational_policy_halted": "Processing is paused after a provider or usage problem. Saved results remain available.",
    "operational_credits_exhausted": "The recorded free provider credits cannot cover this document.",
    "operational_dispatch_consumed": "This operation already has a provider reservation; it will not be submitted again.",
}


class OperationalPolicyError(ValueError):
    def __init__(self, code="operational_policy_invalid"):
        self.code = code
        self.message = MESSAGES.get(code, "The saved provider policy or usage record does not match this operation.")
        super().__init__(self.message)


class OperationalProviderPolicy(Contract):
    policy: Literal["operational-free-account/v1"] = "operational-free-account/v1"
    id: UUID
    provider: Provider
    account_reference: Reference
    credential_sha256: Digest
    observed_at: AwareDatetime
    approved_at: AwareDatetime
    valid_until: AwareDatetime
    authorization_reference: Reference
    authorization_evidence_sha256: Digest
    account_evidence_sha256: Digest
    evidence_kind: Literal["live_account_observation", "synthetic_mock"]
    funding_observation: Literal["promotional_prepaid_access"]
    observed_balance: Amount
    observed_balance_unit: Literal["LlamaCloud credits", "Sarvam API credits"]
    initial_credit_balance: Amount | None = None
    no_payment_method_verified: Literal[True]
    auto_reload_disabled_verified: Literal[True]
    pause_on_exhaustion_verified: Literal[True] | None = None
    zero_paid_purchase_intent: Literal[True] = True
    provider_invoice_guarantee: Literal[False] = False

    @field_validator("no_payment_method_verified", "auto_reload_disabled_verified", "zero_paid_purchase_intent", mode="before")
    @classmethod
    def affirmative(cls, value):
        if value is not True:
            raise ValueError("Explicit verified free-account conditions are required")
        return value

    @model_validator(mode="after")
    def scope(self) -> Self:
        if (not self.observed_at <= self.approved_at < self.valid_until <= APPROVED_LOCAL_HTTPS_DEADLINE
                or self.observed_balance <= 0):
            raise ValueError("Original account evidence and the approved local HTTPS lifetime are required")
        if self.provider == "llamaparse":
            if (self.observed_balance_unit != "LlamaCloud credits" or self.pause_on_exhaustion_verified is not True
                    or self.initial_credit_balance is None or self.initial_credit_balance != self.observed_balance):
                raise ValueError("Llama balance must use the observed free-credit unit")
        elif (self.observed_balance_unit != "Sarvam API credits" or self.initial_credit_balance is not None
              or self.pause_on_exhaustion_verified is not None):
            raise ValueError("Sarvam API credits cannot be converted into an INR budget implicitly")
        return self


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _manifest(policy):
    payload = policy.model_dump(mode="json")
    return payload, sha256(_canonical(payload)).hexdigest()


def _serialize(conn):
    # Existing worker locks 103/107 are taken before this independent ledger lock.
    conn.execute("SELECT pg_advisory_xact_lock(729041,120)")


def _evidence(value):
    if not isinstance(value, bytes) or not 0 < len(value) <= 2 * 1024 * 1024:
        raise OperationalPolicyError()
    return sha256(value).hexdigest()


def register_operational_policy(database, policy, *, authorization_evidence: bytes, account_evidence: bytes):
    """Create once, or verify identical registration; never replenish an account."""
    policy = OperationalProviderPolicy.model_validate(policy.model_dump(mode="json"))
    if (_evidence(authorization_evidence) != policy.authorization_evidence_sha256
            or _evidence(account_evidence) != policy.account_evidence_sha256):
        raise OperationalPolicyError()
    payload, fingerprint = _manifest(policy)
    with database.connect() as conn:
        _serialize(conn)
        existing = conn.execute("SELECT * FROM product.operational_provider_policies WHERE id=%s OR (provider=%s AND (account_reference=%s OR credential_sha256=%s))",
                                (policy.id, policy.provider, policy.account_reference, policy.credential_sha256)).fetchall()
        if existing:
            if len(existing) != 1 or existing[0]["id"] != policy.id or existing[0]["manifest_sha256"] != fingerprint or existing[0]["payload"] != payload:
                raise OperationalPolicyError("operational_policy_immutable")
            return
        current = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
        if not policy.approved_at <= current < policy.valid_until:
            raise OperationalPolicyError("operational_policy_expired")
        conn.execute("""INSERT INTO product.operational_provider_policies
            (id,provider,account_reference,credential_sha256,manifest_sha256,payload)
            VALUES(%s,%s,%s,%s,%s,%s)""", (policy.id, policy.provider, policy.account_reference,
                policy.credential_sha256, fingerprint, Jsonb(payload)))


def get_operational_policy(conn, policy_id, *, provider=None, credential_sha256=None,
                           synthetic_for_mock=False, require_active=True):
    row = conn.execute("SELECT * FROM product.operational_provider_policies WHERE id=%s", (policy_id,)).fetchone()
    if row is None:
        raise OperationalPolicyError("operational_policy_missing")
    policy = OperationalProviderPolicy.model_validate(row["payload"])
    if (_manifest(policy)[1] != row["manifest_sha256"] or policy.id != row["id"]
            or policy.provider != row["provider"] or policy.account_reference != row["account_reference"]
            or policy.credential_sha256 != row["credential_sha256"]
            or provider is not None and provider != policy.provider
            or credential_sha256 is not None and credential_sha256 != policy.credential_sha256):
        raise OperationalPolicyError()
    if policy.evidence_kind == "synthetic_mock" and not synthetic_for_mock:
        raise OperationalPolicyError("operational_policy_synthetic")
    if require_active:
        current = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
        if not policy.approved_at <= current < policy.valid_until:
            raise OperationalPolicyError("operational_policy_expired")
        if conn.execute("SELECT product.operational_effective_halt(%s) AS reason", (policy.id,)).fetchone()["reason"]:
            raise OperationalPolicyError("operational_policy_halted")
    return policy


def _amount(value):
    try:
        if isinstance(value, bool):
            raise ValueError()
        amount = Decimal(str(value))
        if not amount.is_finite() or not 0 <= amount <= Decimal(10**12) or amount.as_tuple().exponent < -9:
            raise ValueError()
        return amount
    except (ValueError, ArithmeticError):
        raise OperationalPolicyError() from None


def _totals(conn, policy_id):
    return conn.execute("""SELECT count(*) AS operations,
        coalesce(sum(r.reserved_amount),0) AS total_reserved,
        coalesce(sum(o.actual_amount),0) AS total_actual,
        coalesce(sum(CASE WHEN o.actual_amount IS NULL THEN r.reserved_amount ELSE o.actual_amount END),0) AS committed,
        count(*) FILTER(WHERE o.actual_amount IS NULL) AS unresolved
        FROM product.operational_provider_reservations r LEFT JOIN product.operational_provider_outcomes o
        ON o.operation_id=r.operation_id WHERE r.policy_id=%s""", (policy_id,)).fetchone()


def reserve_operational_dispatch(conn, policy_id, operation_id, *, owner_key, request_sha256,
                                 source_sha256, settings_sha256, reserved_amount, unit,
                                 synthetic_for_mock=False):
    """Atomically reserve BEFORE the existing worker transaction commits its POST intent.

    The worker's qualified settings/page or token guard must compute reserved_amount;
    this shared ledger then prevents cross-job balance reuse. A duplicate is never
    a dispatch permit, even when every supplied field is identical.
    """
    from pydantic import TypeAdapter
    _serialize(conn)
    policy = get_operational_policy(conn, policy_id, synthetic_for_mock=synthetic_for_mock)
    amount = _amount(reserved_amount)
    expected_unit = "llama_credits" if policy.provider == "llamaparse" else "inr_estimate"
    if (unit != expected_unit or amount <= 0 or not isinstance(owner_key, str)
            or not 1 <= len(owner_key) <= 200 or not owner_key.isprintable()):
        raise OperationalPolicyError()
    for fingerprint in (request_sha256, source_sha256, settings_sha256):
        TypeAdapter(Digest).validate_python(fingerprint)
    if conn.execute("SELECT 1 FROM product.operational_provider_reservations WHERE operation_id=%s", (operation_id,)).fetchone():
        raise OperationalPolicyError("operational_dispatch_consumed")
    totals = _totals(conn, policy.id)
    if policy.provider == "llamaparse" and totals["committed"] + amount > policy.initial_credit_balance:
        raise OperationalPolicyError("operational_credits_exhausted")
    conn.execute("""INSERT INTO product.operational_provider_reservations
        (operation_id,policy_id,owner_key,request_sha256,source_sha256,settings_sha256,reserved_amount,unit)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""", (operation_id, policy.id, owner_key, request_sha256,
            source_sha256, settings_sha256, amount, unit))
    return {"policy_id": str(policy.id), "operation_id": str(operation_id), "reserved_amount": str(amount), "unit": unit}


def halt_operational_policy(conn, policy_id, reason):
    """Append-only halt: restart and another policy ID cannot erase this decision."""
    _serialize(conn)
    if not isinstance(reason, str) or not 1 <= len(reason) <= 100 or not all(c.islower() or c.isdigit() or c == "_" for c in reason):
        raise OperationalPolicyError()
    conn.execute("INSERT INTO product.operational_provider_halts(policy_id,reason) VALUES(%s,%s) ON CONFLICT DO NOTHING",
                 (policy_id, reason))


def settle_operational_dispatch(conn, policy_id, operation_id, *, status, actual_amount=None, reason=None):
    """Record observed usage once; missing usage remains fully reserved and halts."""
    _serialize(conn)
    if status not in {"succeeded", "rejected", "failed", "unknown"}:
        raise OperationalPolicyError()
    if reason is not None and (not isinstance(reason, str) or not 1 <= len(reason) <= 100
            or not all(c.islower() or c.isdigit() or c == "_" for c in reason)):
        raise OperationalPolicyError()
    amount = _amount(actual_amount) if actual_amount is not None else None
    if status == "unknown" and amount is not None:
        raise OperationalPolicyError()
    reservation = conn.execute("SELECT * FROM product.operational_provider_reservations WHERE operation_id=%s AND policy_id=%s",
                               (operation_id, policy_id)).fetchone()
    if reservation is None:
        raise OperationalPolicyError("operational_reservation_missing")
    halt = ("provider_dispatch_unknown" if status == "unknown" else "provider_usage_unknown" if amount is None
            else "provider_usage_exceeded_reservation" if amount > reservation["reserved_amount"]
            else reason if reason in HALTING_REASONS else None)
    payload = {"status": status, "actual_amount": amount, "reason": reason, "halt_reason": halt}
    existing = conn.execute("SELECT status,actual_amount,reason,halt_reason FROM product.operational_provider_outcomes WHERE operation_id=%s",
                            (operation_id,)).fetchone()
    if existing is not None:
        if existing != payload:
            raise OperationalPolicyError("operational_outcome_immutable")
        return
    conn.execute("""INSERT INTO product.operational_provider_outcomes(operation_id,status,actual_amount,reason,halt_reason)
        VALUES(%s,%s,%s,%s,%s)""", (operation_id, status, amount, reason, halt))
    if halt:
        halt_operational_policy(conn, policy_id, halt)


registered_operational_policy = get_operational_policy


def operational_policy_status(database, policy_id, *, synthetic_for_mock=False):
    """Read-only reporting; it cannot grant allowance, register or renew a policy."""
    with database.connect() as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        policy = get_operational_policy(conn, policy_id, synthetic_for_mock=True, require_active=False)
        totals = _totals(conn, policy.id)
        halted_reason = conn.execute("SELECT product.operational_effective_halt(%s) AS reason", (policy.id,)).fetchone()["reason"]
        reconciled = conn.execute("SELECT count(*) AS n FROM product.operational_usage_reconciliations WHERE policy_id=%s", (policy.id,)).fetchone()["n"]
        disconnects = conn.execute("SELECT count(*) AS n FROM product.operational_disconnect_reconciliations WHERE policy_id=%s", (policy.id,)).fetchone()["n"]
        current = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
    remaining = max(Decimal(0), policy.initial_credit_balance - totals["committed"]) if policy.initial_credit_balance is not None else None
    enabled = bool(policy.approved_at <= current < policy.valid_until and not halted_reason and (remaining is None or remaining > 0)
                   and (policy.evidence_kind != "synthetic_mock" or synthetic_for_mock))
    remaining_text = str(remaining) if remaining is not None else None
    return {"policy_id": str(policy.id), "provider": policy.provider, "evidence_kind": policy.evidence_kind,
        "observed_at": policy.observed_at.isoformat(), "valid_until": policy.valid_until.isoformat(),
        "observed_balance": str(policy.observed_balance), "observed_balance_unit": policy.observed_balance_unit,
        "active": enabled, "enabled": enabled, "halt_reason": halted_reason, "halted_reason": halted_reason,
        "remaining_llama_credits": remaining_text, "remaining_credits": remaining_text,
        "unit": "llama_credits" if policy.provider == "llamaparse" else "inr_estimate",
        **{name: str(value) if isinstance(value, Decimal) else value for name, value in totals.items()},
        "provider_invoice_guarantee": False, "sarvam_balance_to_inr_conversion": None,
        "paid_purchases_authorized": False, "reconciled_operations": reconciled + disconnects,
        "disconnect_reconciliations": disconnects}
