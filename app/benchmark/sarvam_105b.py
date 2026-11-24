"""Offline, controlled-text extraction with regular Sarvam 105B only.

This does not enroll a campaign, read a credential, or dispatch a request. It
uses the same source/schema/prompt as Gemma4 control extraction without changing
that adapter. Vision, Conversations and cross-model parse parents are excluded.

Reviewed 2026-11-17:
https://docs.sarvam.ai/api-reference/chat/chat-completions-v1
https://docs.sarvam.ai/api/token-factory/models/sarvam-105b

V1 explicitly documents JSON null for reasoning off; omission has conflicting
defaults across documents. Hosted context is described as "128K", not an exact
numeric admission/billing guarantee. Reserve 128*1024 input tokens PLUS output
separately as a conservative estimate, not a qualified provider charge bound.
Rates are introductory through 2026, exclude taxes, and do not authorize spend.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import httpx

from .providers import (
    BenchmarkProviderError, PROMPT_VERSION, _token, canonical_bytes,
    canonical_hash, decode_response, strict_json,
)
from .sarvam import SarvamCredentials, SarvamResponse, build_sarvam_request


SARVAM_105B_MODEL = "sarvam-105b"
SARVAM_105B_BASE_URL = "https://api.sarvam.ai/v1"
SARVAM_105B_ADAPTER = "sarvam-105b-control-offline/1"
SARVAM_105B_INPUT_RESERVATION = 131_072
SARVAM_105B_MAX_OUTPUT = 4096
SARVAM_105B_MAX_REQUEST_BYTES = 1_000_000  # local safeguard, not a claimed API limit
SARVAM_105B_INPUT_INR_PER_MILLION = Decimal("10")
SARVAM_105B_OUTPUT_INR_PER_MILLION = Decimal("25")
SARVAM_105B_PRICE_VALID_THROUGH = "2026-12-31"
SARVAM_105B_PRICE_REFERENCE = "https://docs.sarvam.ai/api/token-factory/models/sarvam-105b"
SARVAM_105B_RESERVATION_METHOD = "128k-interpreted-as-131072-input-plus-separate-output-estimate/1"


def _cost(input_tokens: int, output_tokens: int) -> str:
    return str((input_tokens * SARVAM_105B_INPUT_INR_PER_MILLION
                + output_tokens * SARVAM_105B_OUTPUT_INR_PER_MILLION) / 1_000_000)


def canonical_sarvam_105b_endpoint(value: str) -> str:
    if value not in (SARVAM_105B_BASE_URL, SARVAM_105B_BASE_URL + "/"):
        raise BenchmarkProviderError("invalid_sarvam_105b_endpoint")
    return SARVAM_105B_BASE_URL


@dataclass(frozen=True)
class Sarvam105BPreparedRequest:
    body: dict = field(repr=False)
    response_schema: dict = field(repr=False)
    input_sha256: str
    request_sha256: str
    page_count: int
    request_bytes: int
    text_token_estimate: int
    output_token_reservation: int
    reserved_inr: str
    input_token_reservation: int = SARVAM_105B_INPUT_RESERVATION
    reservation_method: str = SARVAM_105B_RESERVATION_METHOD
    provider: str = "sarvam"
    model: str = SARVAM_105B_MODEL
    stage: str = "control_extract"
    method: str = "POST"
    url_path: str = "/chat/completions"
    currency: str = "INR"
    taxes_included: bool = False
    provider_bound_verified: bool = False
    price_valid_through: str = SARVAM_105B_PRICE_VALID_THROUGH


def _request_hash(body: dict) -> str:
    return canonical_hash({"adapter": SARVAM_105B_ADAPTER, "prompt": PROMPT_VERSION,
                           "method": "POST", "base_url": SARVAM_105B_BASE_URL,
                           "path": "/chat/completions", "body": body})


def build_sarvam_105b_request(case: dict, manifest_dir: Path, *, max_output_tokens: int = 4096,
                             max_text_bytes: int = 160_000) -> Sarvam105BPreparedRequest:
    """Prepare identical canonical control text; no images, oracle or parent read."""
    if type(max_output_tokens) is not int or not 1 <= max_output_tokens <= SARVAM_105B_MAX_OUTPUT:
        raise BenchmarkProviderError("invalid_stage_limits")
    control = build_sarvam_request(case, "control_extract", manifest_dir,
                                   max_output_tokens=max_output_tokens, max_text_bytes=max_text_bytes)
    body = deepcopy(control.body)
    body.update(model=SARVAM_105B_MODEL, reasoning_effort=None)
    # Same message content and nullable schema; only the provider protocol
    # differs. The small extra wire fields also count toward the text estimate.
    wire = canonical_bytes(body)
    estimate = control.text_token_estimate + len(wire) - control.request_bytes
    if len(wire) > max_text_bytes:
        raise BenchmarkProviderError("text_byte_limit")
    if len(wire) > SARVAM_105B_MAX_REQUEST_BYTES:
        raise BenchmarkProviderError("request_byte_limit")
    if estimate > SARVAM_105B_INPUT_RESERVATION:
        raise BenchmarkProviderError("input_reservation_exceeded")
    return Sarvam105BPreparedRequest(body, deepcopy(control.response_schema), control.input_sha256,
                                    _request_hash(body), control.page_count, len(wire), estimate,
                                    max_output_tokens, _cost(SARVAM_105B_INPUT_RESERVATION, max_output_tokens))


def prepare_sarvam_105b_http_request(prepared: Sarvam105BPreparedRequest, credentials: SarvamCredentials, *,
                                    endpoint: str = SARVAM_105B_BASE_URL) -> httpx.Request:
    """Build HTTP bytes only. This helper has no client, transport or authorization."""
    base = canonical_sarvam_105b_endpoint(endpoint)
    if (type(prepared) is not Sarvam105BPreparedRequest or type(credentials) is not SarvamCredentials
            or prepared.model != SARVAM_105B_MODEL or prepared.provider != "sarvam"
            or prepared.stage != "control_extract" or prepared.method != "POST"
            or prepared.url_path != "/chat/completions"
            or _request_hash(prepared.body) != prepared.request_sha256
            or prepared.body.get("model") != SARVAM_105B_MODEL
            or "reasoning_effort" not in prepared.body or prepared.body["reasoning_effort"] is not None
            or type(prepared.output_token_reservation) is not int
            or not 1 <= prepared.output_token_reservation <= SARVAM_105B_MAX_OUTPUT
            or prepared.body.get("max_tokens") != prepared.output_token_reservation
            or prepared.body.get("response_format", {}).get("json_schema", {}).get("schema") != prepared.response_schema):
        raise BenchmarkProviderError("prepared_request_changed")
    raw = canonical_bytes(prepared.body)
    if len(raw) > SARVAM_105B_MAX_REQUEST_BYTES or len(raw) != prepared.request_bytes:
        raise BenchmarkProviderError("request_byte_limit")
    return httpx.Request("POST", base + prepared.url_path, content=raw,
                         headers={"Content-Type": "application/json", "api-subscription-key": credentials.api_key})


def decode_sarvam_105b_response(prepared: Sarvam105BPreparedRequest, raw: bytes, status_code: int) -> SarvamResponse:
    """Retain exact bytes and nullable usage; price only the expected model."""
    result = decode_response(prepared, raw, status_code)
    result.update(estimated_inr=None, observed_inr=None, currency="INR", taxes_included=False,
                  price_valid_through=SARVAM_105B_PRICE_VALID_THROUGH,
                  usage_exceeds_reservation=False, reasoning_observed=False,
                  halt_dispatch=True, retry_permitted=False)
    if status_code in {401, 403, 402, 413, 429}:
        result["error_code"] = {401: "invalid_credential", 403: "invalid_credential",
                                402: "quota_exhausted", 413: "request_byte_limit", 429: "rate_limited"}[status_code]
    prompt, completion = result["input_tokens"], result["output_tokens"]
    if result["provider_model"] == SARVAM_105B_MODEL and prompt is not None and completion is not None:
        result["estimated_inr"] = _cost(prompt, completion)
    result["usage_exceeds_reservation"] = ((prompt is not None and prompt > prepared.input_token_reservation)
                                            or (completion is not None and completion > prepared.output_token_reservation))
    if status_code == 200:
        if result["provider_model"] != SARVAM_105B_MODEL:
            result.update(status="failed", output=None, error_code="unexpected_model")
        try:
            data = strict_json(raw)
            choices = data.get("choices") if isinstance(data, dict) else None
            message = choices[0].get("message") if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict) else None
            usage = data.get("usage") if isinstance(data, dict) else None
            details = usage.get("completion_tokens_details") if isinstance(usage, dict) else None
            reasoning = _token(details.get("reasoning_tokens")) if isinstance(details, dict) else None
            trace = message.get("reasoning_content") if isinstance(message, dict) else None
            # Absence is not proof of private reasoning being disabled. Positive
            # reported reasoning contradicts this exact requested configuration.
            result["reasoning_observed"] = bool(reasoning or (isinstance(trace, str) and trace.strip()))
            if result["status"] == "completed" and isinstance(message, dict) and message.get("refusal"):
                result.update(status="failed", output=None, error_code="incomplete_response")
            if result["status"] == "completed" and result["reasoning_observed"]:
                result.update(status="failed", output=None, error_code="unexpected_reasoning")
        except BenchmarkProviderError:
            pass  # generic decoder has already marked malformed JSON invalid
    result["halt_dispatch"] = (result["status"] != "completed" or prompt is None or completion is None
                               or result["usage_exceeds_reservation"] or result["reasoning_observed"])
    return SarvamResponse(raw, result, sha256(raw).hexdigest())
