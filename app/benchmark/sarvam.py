"""Offline Gemma 4 preparation; this module cannot dispatch provider requests.

This is deliberately separate from the frozen Gemini/Qwen campaign and its USD
ledger. INR estimates exclude taxes, are not invoices, and do not authorize paid
spend. A future dispatcher still needs a reviewed finite, free-only policy.

Reviewed 2026-11-17:
https://docs.sarvam.ai/api-reference/chat/chat-completions-v2
https://docs.sarvam.ai/api/token-factory/models/gemma-4-31b
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import httpx
from jsonschema import Draft202012Validator
from PIL import Image

from .providers import (
    BenchmarkProviderError, EXTRACTION_INSTRUCTION, MAX_IMAGE_PIXELS, MAX_IMAGES,
    PARSE_INSTRUCTION, PROMPT_VERSION, STAGE_OUTPUT_LIMITS, TOKEN_FRAMING_RESERVE,
    _pages, _token, canonical_bytes, canonical_hash, extraction_response_schema,
    parse_response_schema, read_verified_file, strict_json,
)


SARVAM_MODEL = "gemma4"
SARVAM_BASE_URL = "https://api.sarvam.ai/v2"
SARVAM_KEY_ENV = "TAFFYBOP_SARVAM_API_KEY"
SARVAM_ADAPTER = "sarvam-gemma4-chat-offline/1"
SARVAM_MAX_REQUEST_BYTES = 10_485_760
SARVAM_CONTEXT_TOKENS = 262_144
SARVAM_INPUT_INR_PER_MILLION = Decimal("35")
SARVAM_OUTPUT_INR_PER_MILLION = Decimal("90")
SARVAM_PRICE_REFERENCE = "https://docs.sarvam.ai/api/token-factory/models/gemma-4-31b"
SARVAM_BOUND_METHOD = "documented-accepted-context-minus-requested-output/1"


def canonical_sarvam_endpoint(value: str) -> str:
    if value not in (SARVAM_BASE_URL, SARVAM_BASE_URL + "/"):
        raise BenchmarkProviderError("invalid_sarvam_endpoint")
    return SARVAM_BASE_URL


def _cost(input_tokens: int, output_tokens: int) -> str:
    return str((input_tokens * SARVAM_INPUT_INR_PER_MILLION
                + output_tokens * SARVAM_OUTPUT_INR_PER_MILLION) / 1_000_000)


@dataclass(frozen=True)
class SarvamCredentials:
    """Explicitly supplied app credential; never shown in repr or request body."""

    api_key: str = field(repr=False)

    def __post_init__(self):
        if (not isinstance(self.api_key, str) or not 1 <= len(self.api_key) <= 4096
                or not self.api_key.isascii() or not self.api_key.isprintable()
                or any(c.isspace() for c in self.api_key)):
            raise BenchmarkProviderError("invalid_sarvam_credential")

    @property
    def sha256(self) -> str:
        return sha256(self.api_key.encode("ascii")).hexdigest()


def sarvam_credentials_from_mapping(environment: Mapping[str, str]) -> SarvamCredentials:
    """Read only the dedicated name from a caller-supplied mapping, never ambient keys."""
    value = environment.get(SARVAM_KEY_ENV)
    if value is None:
        raise BenchmarkProviderError("sarvam_credential_missing")
    return SarvamCredentials(value)


@dataclass(frozen=True)
class SarvamPreparedRequest:
    stage: str
    body: dict = field(repr=False)
    response_schema: dict = field(repr=False)
    input_sha256: str
    request_sha256: str
    page_count: int
    request_bytes: int
    text_token_estimate: int
    input_token_upper_bound: int
    output_token_reservation: int
    reserved_inr: str
    model: str = SARVAM_MODEL
    provider: str = "sarvam"
    url_path: str = "/chat/completions"
    method: str = "POST"
    token_bound_method: str = SARVAM_BOUND_METHOD
    currency: str = "INR"
    taxes_included: bool = False


def _request_hash(body: dict) -> str:
    return canonical_hash({"adapter": SARVAM_ADAPTER, "prompt": PROMPT_VERSION,
                           "method": "POST", "base_url": SARVAM_BASE_URL,
                           "path": "/chat/completions", "body": body})


def build_sarvam_request(case: dict, stage: str, manifest_dir: Path, *,
                         parent_output=None, max_output_tokens: int | None = None,
                         max_text_bytes: int = 160_000) -> SarvamPreparedRequest:
    """Prepare source-verified bytes; no campaign enrollment, gold, key or network.

    The token bound is the documented *accepted-request* context bound, not a
    prediction of image tokens or assurance that every prepared request fits.
    No 64K image bound is asserted. All stages reserve the full bound; the text
    byte estimate is exposed separately and never reduces that reservation.
    The image/page limits below are local safeguards, not Sarvam API promises.
    """
    if not isinstance(stage, str) or stage not in STAGE_OUTPUT_LIMITS:
        raise BenchmarkProviderError("invalid_stage_limits")
    output_cap = STAGE_OUTPUT_LIMITS[stage] if max_output_tokens is None else max_output_tokens
    if (type(output_cap) is not int or not 1 <= output_cap <= STAGE_OUTPUT_LIMITS[stage]
            or type(max_text_bytes) is not int or not 1 <= max_text_bytes <= 160_000):
        raise BenchmarkProviderError("invalid_stage_limits")
    if not isinstance(case, dict) or not isinstance(case.get("page_images"), list):
        raise BenchmarkProviderError("invalid_source_pages")
    count = len(case["page_images"])
    if not 1 <= count <= MAX_IMAGES:
        raise BenchmarkProviderError("page_limit")
    content = []
    if stage == "vision_parse":
        if parent_output is not None:
            raise BenchmarkProviderError("unexpected_parent")
        schema = parse_response_schema(count)
        instruction = PARSE_INSTRUCTION
        content.append({"type": "text", "text": "Transcribe the following numbered pages. Preserve all tables and footnotes."})
        inputs = []
        for number, ref in enumerate(case["page_images"], 1):
            if (not isinstance(ref, dict) or type(ref.get("page_number")) is not int
                    or ref["page_number"] != number
                    or type(ref.get("original_page_number")) is not int or ref["original_page_number"] < 1
                    or type(ref.get("width")) is not int or type(ref.get("height")) is not int
                    or ref.get("media_type") not in {"image/png", "image/jpeg"}):
                raise BenchmarkProviderError("invalid_image_reference")
            raw = read_verified_file(manifest_dir, ref, maximum=SARVAM_MAX_REQUEST_BYTES)
            try:
                with Image.open(BytesIO(raw)) as im:
                    if (im.format not in {"PNG", "JPEG"} or im.size != (ref["width"], ref["height"])
                            or (im.format == "PNG") != (ref["media_type"] == "image/png")):
                        raise BenchmarkProviderError("image_metadata_mismatch")
                    if im.width < 32 or im.height < 32 or im.width * im.height > MAX_IMAGE_PIXELS:
                        raise BenchmarkProviderError("image_pixel_limit")
                    im.verify()
            except (OSError, SyntaxError, Image.DecompressionBombError):
                raise BenchmarkProviderError("invalid_image") from None
            inputs.append({key: ref[key] for key in
                           ("page_number", "original_page_number", "sha256", "width", "height", "media_type")})
            content.extend([
                {"type": "text", "text": f"Excerpt page {number} (original page {ref['original_page_number']}):"},
                {"type": "image_url", "image_url": {"url": f"data:{ref['media_type']};base64,{base64.b64encode(raw).decode('ascii')}"}},
            ])
        input_hash = canonical_hash({"page_images": inputs})
    else:
        try:
            schema_value = strict_json(read_verified_file(manifest_dir, case["extraction_schema"], maximum=65_536))
            schema = extraction_response_schema(schema_value)
        except KeyError:
            raise BenchmarkProviderError("invalid_file_reference") from None
        instruction = EXTRACTION_INSTRUCTION
        if stage == "control_extract":
            if parent_output is not None:
                raise BenchmarkProviderError("unexpected_parent")
            try:
                source = _pages(strict_json(read_verified_file(manifest_dir, case["text"])), count)
            except KeyError:
                raise BenchmarkProviderError("invalid_file_reference") from None
        else:
            source = _pages(parent_output, count, parsed=True)
        input_hash = canonical_hash(source)
        content.append({"type": "text", "text": canonical_bytes({"schema": schema_value, "document": source}).decode("utf-8")})
    body = {"model": SARVAM_MODEL, "messages": [
        {"role": "system", "content": instruction}, {"role": "user", "content": content}],
        "temperature": 0, "n": 1, "stream": False, "max_tokens": output_cap,
        "response_format": {"type": "json_schema", "json_schema": {
            "name": "taffybop_comparison", "strict": True, "schema": schema}}}
    # On Gemma4 omission explicitly disables reasoning. Do not borrow other
    # providers' enable_thinking, max_pixels or max_completion_tokens fields.
    text_body = deepcopy(body)
    for part in text_body["messages"][1]["content"]:
        if part["type"] == "image_url":
            part["image_url"]["url"] = ""
    text_bytes = len(canonical_bytes(text_body))
    text_estimate = text_bytes + len(canonical_bytes(schema)) + TOKEN_FRAMING_RESERVE
    if text_bytes > max_text_bytes:
        raise BenchmarkProviderError("text_byte_limit")
    request_bytes = len(canonical_bytes(body))
    if request_bytes > SARVAM_MAX_REQUEST_BYTES:
        raise BenchmarkProviderError("request_byte_limit")
    input_bound = SARVAM_CONTEXT_TOKENS - output_cap
    if text_estimate > input_bound:
        raise BenchmarkProviderError("input_reservation_exceeded")
    return SarvamPreparedRequest(stage, body, deepcopy(schema), input_hash, _request_hash(body), count,
                                 request_bytes, text_estimate, input_bound, output_cap,
                                 _cost(input_bound, output_cap))


def prepare_sarvam_http_request(prepared: SarvamPreparedRequest, credentials: SarvamCredentials, *,
                                endpoint: str = SARVAM_BASE_URL) -> httpx.Request:
    """Construct (never send) one HTTP request, pinning host and exact body digest."""
    base = canonical_sarvam_endpoint(endpoint)
    if (type(prepared) is not SarvamPreparedRequest or type(credentials) is not SarvamCredentials
            or prepared.model != SARVAM_MODEL or prepared.provider != "sarvam"
            or prepared.method != "POST" or prepared.url_path != "/chat/completions"
            or _request_hash(prepared.body) != prepared.request_sha256
            or prepared.body.get("model") != SARVAM_MODEL
            or prepared.body.get("max_tokens") != prepared.output_token_reservation
            or prepared.body.get("response_format", {}).get("json_schema", {}).get("schema") != prepared.response_schema):
        raise BenchmarkProviderError("prepared_request_changed")
    raw = canonical_bytes(prepared.body)
    if len(raw) > SARVAM_MAX_REQUEST_BYTES or len(raw) != prepared.request_bytes:
        raise BenchmarkProviderError("request_byte_limit")
    return httpx.Request("POST", base + prepared.url_path, content=raw,
                         headers={"Content-Type": "application/json", "api-subscription-key": credentials.api_key})


@dataclass(frozen=True)
class SarvamResponse:
    """Exact provider bytes retained alongside validated, nullable observations."""

    raw: bytes = field(repr=False)
    observation: dict = field(repr=False)
    raw_sha256: str


def decode_sarvam_response(prepared: SarvamPreparedRequest, raw: bytes, status_code: int) -> SarvamResponse:
    result = {"status": "failed", "output": None, "input_tokens": None, "output_tokens": None,
              "provider_model": None, "provider_response_id": None, "http_status": status_code,
              "error_code": "provider_rejected", "estimated_inr": None, "observed_inr": None,
              "currency": "INR", "taxes_included": False, "usage_exceeds_reservation": False,
              "halt_dispatch": status_code != 200, "retry_permitted": False}
    if status_code == 408 or status_code >= 500 or 300 <= status_code < 400:
        result.update(status="unknown", error_code="provider_uncertain")
    if status_code in {401, 403, 402, 413, 429}:
        result["error_code"] = {401: "invalid_credential", 403: "invalid_credential",
                                402: "quota_exhausted", 413: "request_byte_limit", 429: "rate_limited"}[status_code]
    try:
        data = strict_json(raw)
        if not isinstance(data, dict):
            raise BenchmarkProviderError("invalid_response")
        usage = data.get("usage")
        if isinstance(usage, dict):
            result["input_tokens"] = _token(usage.get("prompt_tokens"))
            result["output_tokens"] = _token(usage.get("completion_tokens"))
        for dest, source in (("provider_model", "model"), ("provider_response_id", "id")):
            value = data.get(source)
            if isinstance(value, str) and 0 < len(value) <= 200:
                result[dest] = value
        prompt, output = result["input_tokens"], result["output_tokens"]
        if result["provider_model"] == SARVAM_MODEL and prompt is not None and output is not None:
            # completion_tokens already includes reasoning. No cached discount
            # or missing-token zero is invented; this remains a rate estimate.
            # A missing/different reported model has no reviewed price here,
            # even if usage exists on a failed HTTP response.
            result["estimated_inr"] = _cost(prompt, output)
        result["usage_exceeds_reservation"] = ((prompt is not None and prompt > prepared.input_token_upper_bound)
                                                or (output is not None and output > prepared.output_token_reservation))
        if status_code != 200:
            return SarvamResponse(raw, result, sha256(raw).hexdigest())
        choices = data.get("choices")
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            raise BenchmarkProviderError("invalid_response")
        choice, message = choices[0], choices[0].get("message")
        if not isinstance(message, dict):
            raise BenchmarkProviderError("invalid_response")
        if (choice.get("finish_reason") != "stop" or message.get("tool_calls")
                or message.get("function_call") or message.get("refusal")):
            result["error_code"] = "incomplete_response"
        elif result["provider_model"] != SARVAM_MODEL:
            result["error_code"] = "unexpected_model"
        else:
            text = message.get("content")
            if not isinstance(text, str):
                raise BenchmarkProviderError("invalid_response")
            value = strict_json(text.encode("utf-8"))
            Draft202012Validator(prepared.response_schema).validate(value)
            if prepared.stage == "vision_parse":
                _pages(value, prepared.page_count, parsed=True)
            result.update(status="completed", output=value, error_code=None)
    except Exception:
        if status_code == 200:
            result["error_code"] = "invalid_response"
    result["halt_dispatch"] = (result["status"] != "completed" or result["input_tokens"] is None
                               or result["output_tokens"] is None or result["usage_exceeds_reservation"])
    return SarvamResponse(raw, result, sha256(raw).hexdigest())
