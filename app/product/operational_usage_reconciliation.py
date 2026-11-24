"""Privileged, explicit reconciliation of a pre-026 accounting misclassification.

No provider/storage I/O, retry, credit release, policy replacement or mutation of
historical facts. Pass the exact retained raw bytes and private operator evidence.
Prepare is read-only. Apply checks its exact proposal digest and all original
bindings again under the worker/account locks. Not exposed to HTTP or workers.
"""
from decimal import Decimal
from hashlib import sha256
import json
from uuid import UUID

from psycopg.types.json import Jsonb

from app.product.extraction_models import ExtractionSettings
from app.product.extraction_provider import _json
from app.product.extraction_provider_budget import PRICE_VERSION
from app.product.operational_policy import OperationalPolicyError, get_operational_policy
from app.product.sarvam_extraction import decode_observation


class UsageReconciliationError(ValueError):
    pass


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def proposal_sha256(proposal):
    return sha256(_canonical(proposal)).hexdigest()


def _prepare(conn, policy_id, operation_id, raw, operator_reference, evidence, synthetic_for_mock):
    if (not isinstance(policy_id, UUID) or not isinstance(operation_id, UUID)
            or not isinstance(raw, bytes) or not 0 < len(raw) <= 2 * 1024 * 1024
            or not isinstance(evidence, bytes) or not 0 < len(evidence) <= 2 * 1024 * 1024
            or not isinstance(operator_reference, str) or not 8 <= len(operator_reference) <= 200
            or not operator_reference.isprintable()):
        raise UsageReconciliationError("Exact retained bytes and a private operator evidence reference are required")
    policy = get_operational_policy(conn, policy_id, provider="sarvam", synthetic_for_mock=synthetic_for_mock, require_active=False)
    now = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
    if not policy.approved_at <= now < policy.valid_until:
        raise UsageReconciliationError("Original policy evidence has expired")
    snapshot = conn.execute("SELECT product.operational_recovery_snapshot(%s,%s) AS value", (policy_id, operation_id)).fetchone()["value"]
    try:
        run, artifact = snapshot["run"], snapshot["artifact"]
        payload = run["payload"]
        settings = ExtractionSettings.model_validate(payload["settings"])
        reservation = next(r for r in snapshot["reservations"] if r["operation_id"] == str(operation_id))
        outcome = next(o for o in snapshot["outcomes"] if o["operation_id"] == str(operation_id))
        budget = snapshot["provider_reservation"]
        old = snapshot["provider_outcome"]
        events = snapshot["events"]
        if (len(events) != 1 or not events[0]["legacy"] or events[0]["reason"] != "provider_dispatch_unknown"
                or payload["status"] != "failed" or payload["issues"] != ["extraction_incomplete_response"]
                or outcome["status"] != "unknown" or outcome["actual_amount"] is not None
                or outcome["halt_reason"] != "provider_dispatch_unknown" or outcome["reason"] != "extraction_incomplete_response"
                or old["result_status"] != "failed" or old["actual_estimated_cost_inr"] is not None
                or old["halt_reason"] != "extraction_incomplete_response"
                or payload["usage"].get("estimate_price_version") is not None
                or artifact["sha256"] != sha256(raw).hexdigest() or artifact["size_bytes"] != len(raw)
                or run["owner_key"] != reservation["owner_key"]
                or budget["request_sha256"] != reservation["request_sha256"]
                or snapshot["dispatch"]["request_sha256"] != reservation["request_sha256"]
                or snapshot["budget"]["account_evidence"]["operational_policy_id"] != str(policy_id)
                or snapshot["budget"]["account_evidence"]["credential_sha256"] != policy.credential_sha256):
            raise ValueError()
        outcomes = {o["operation_id"]: o for o in snapshot["outcomes"]}
        for other in snapshot["reservations"]:
            if other["operation_id"] == str(operation_id):
                continue
            result = outcomes.get(other["operation_id"])
            if (result is None or result["halt_reason"] is not None or result["actual_amount"] is None
                    or Decimal(str(result["actual_amount"])) > Decimal(str(other["reserved_amount"]))):
                raise ValueError()
        unknown = conn.execute("""SELECT 1 FROM product.extractions WHERE payload->'settings'->>'provider'='sarvam'
            AND payload->>'status' IN ('extracting','submission_unknown') LIMIT 1""").fetchone()
        active = conn.execute("""SELECT 1 FROM product.documents WHERE (owner_key,id)=(%s,%s)
            AND state='active' AND (expires_at IS NULL OR expires_at>clock_timestamp())""",
            (run['owner_key'],run['document_id'])).fetchone()
        if unknown or not active:
            raise ValueError()
        data = _json(raw)
        choices = data["choices"]
        if (len(choices) != 1 or choices[0]["finish_reason"] != "length"
                or type(data["usage"].get("total_tokens")) is not int
                or data["usage"]["total_tokens"] != data["usage"]["prompt_tokens"] + data["usage"]["completion_tokens"]):
            raise ValueError()
        # Decoder validates exact model, positive integer/summed bounded usage,
        # ordinary content, no tools/refusal/reasoning. It MUST still reject output.
        observed = decode_observation(raw, 200, settings)
        if (observed.error != "extraction_incomplete_response" or observed.output is not None
                or observed.usage.estimate_price_version != PRICE_VERSION
                or observed.provider_model != payload["provider_model"]
                or observed.usage.input_tokens != payload["usage"]["input_tokens"]
                or observed.usage.output_tokens != payload["usage"]["output_tokens"]
                or old["input_tokens"] != observed.usage.input_tokens or old["output_tokens"] != observed.usage.output_tokens
                or observed.usage.input_tokens > budget["input_token_limit"]
                or observed.usage.output_tokens > budget["output_token_limit"]
                or Decimal(observed.usage.estimated_cost_inr) > Decimal(str(reservation["reserved_amount"]))):
            raise ValueError()
    except (ValueError, TypeError, KeyError, AttributeError, StopIteration, IndexError):
        raise UsageReconciliationError("This is not the exact bounded legacy length-response accounting failure") from None
    return {"version": "legacy-sarvam-length-usage/1", "policy_id": str(policy_id), "operation_id": str(operation_id),
        "legacy_event_id": events[0]["id"], "raw_sha256": artifact["sha256"], "raw_size_bytes": len(raw),
        "model": observed.provider_model, "input_tokens": observed.usage.input_tokens, "output_tokens": observed.usage.output_tokens,
        "estimated_cost_inr": observed.usage.estimated_cost_inr, "price_version": PRICE_VERSION,
        "reserved_amount_unchanged": str(reservation["reserved_amount"]), "request_sha256": reservation["request_sha256"],
        "source_sha256": reservation["source_sha256"], "snapshot_sha256": proposal_sha256(snapshot),
        "operator_reference": operator_reference, "evidence_sha256": sha256(evidence).hexdigest(),
        "http_status_attested": 200, "http_status_evidence": "inferred_from_original_decoder_path", "finish_reason": "length", "original_status_unchanged": "failed"}, snapshot


def prepare(database, policy_id, operation_id, *, raw, operator_reference, evidence, synthetic_for_mock=False):
    """Read-only exact proposal. Operator evidence must corroborate HTTP200 via original decoder path or capture."""
    with database.connect() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        return _prepare(conn, policy_id, operation_id, raw, operator_reference, evidence, synthetic_for_mock)[0]


def apply(database, proposal, *, expected_proposal_sha256, raw, evidence, synthetic_for_mock=False):
    """Apply only the reviewed proposal; all original rows and commitments survive."""
    if proposal_sha256(proposal) != expected_proposal_sha256:
        raise UsageReconciliationError("Proposal digest does not match the reviewed proposal")
    policy_id, operation_id = UUID(proposal["policy_id"]), UUID(proposal["operation_id"])
    with database.connect() as conn:
        for key in (103, 107, 120):
            conn.execute("SELECT pg_advisory_xact_lock(729041,%s)", (key,))
        existing = conn.execute("SELECT proposal_sha256 FROM product.operational_usage_reconciliations WHERE operation_id=%s", (operation_id,)).fetchone()
        if existing:
            if existing["proposal_sha256"] != expected_proposal_sha256:
                raise UsageReconciliationError("Different reconciliation already exists")
            return {"applied": False, "operation_id": str(operation_id), "historical_rows_changed": False}
        current, snapshot = _prepare(conn, policy_id, operation_id, raw, proposal["operator_reference"], evidence, synthetic_for_mock)
        if current != proposal:
            raise UsageReconciliationError("Provider ledger changed after preparation; prepare and review again")
        conn.execute("""INSERT INTO product.operational_usage_reconciliations
            (operation_id,policy_id,legacy_event_id,raw_sha256,input_tokens,output_tokens,estimated_cost_inr,
             price_version,operator_reference,evidence_sha256,proposal_sha256,snapshot)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""", (operation_id,policy_id,proposal["legacy_event_id"],
            proposal["raw_sha256"],proposal["input_tokens"],proposal["output_tokens"],proposal["estimated_cost_inr"],
            PRICE_VERSION,proposal["operator_reference"],proposal["evidence_sha256"],expected_proposal_sha256,Jsonb(snapshot)))
    return {"applied": True, "operation_id": str(operation_id), "historical_rows_changed": False}
