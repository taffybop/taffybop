"""Pinned Sarvam text-extraction protocols for the qualified product worker.

These helpers neither read credentials nor dispatch requests. The worker owns
its durable one-attempt permit and transport. Images and parsing are outside
these text adapters; returned values still require product evidence validation.
Payload/token guards are local limits, not provider billing guarantees.
"""

from dataclasses import replace

import httpx


GEMMA_BASE_URL = "https://api.sarvam.ai/v2"
SARVAM_105B_BASE_URL = "https://api.sarvam.ai/v1"
GEMMA_MAX_REQUEST_BYTES = 10_485_760
SARVAM_105B_MAX_REQUEST_BYTES = 1_000_000
GEMMA_CONTEXT_TOKENS = 262_144
SARVAM_105B_INPUT_LIMIT = 131_072
TOKEN_FRAMING_GUARD = 4096
MAX_PUBLIC_TOKEN_COUNT = 9_007_199_254_740_991  # JSON numbers must remain exact in the browser.


def _protocol(settings):
    from app.product.extraction_models import ExtractionSettings, DISCOVERY_PROMPT_VERSIONS
    from app.product.extraction_provider import ExtractionProviderError

    if (type(settings) is not ExtractionSettings or settings.provider != "sarvam"
            or settings.prompt_version not in {"taffybop-extract/2", *DISCOVERY_PROMPT_VERSIONS}
            or type(settings.max_output_tokens) is not int
            or not 256 <= settings.max_output_tokens <= 4096
            or type(settings.max_input_chars) is not int
            or not 1000 <= settings.max_input_chars <= 120000):
        raise ExtractionProviderError("extraction_protocol_mismatch")
    if (settings.model, settings.adapter_version) == ("gemma4", "sarvam-gemma4-text/1"):
        return GEMMA_BASE_URL, GEMMA_MAX_REQUEST_BYTES, GEMMA_CONTEXT_TOKENS - settings.max_output_tokens
    if (settings.model, settings.adapter_version) == ("sarvam-105b", "sarvam-105b-text/1"):
        return SARVAM_105B_BASE_URL, SARVAM_105B_MAX_REQUEST_BYTES, SARVAM_105B_INPUT_LIMIT
    raise ExtractionProviderError("extraction_protocol_mismatch")


def validate_configuration(configuration):
    """Fail before permit consumption when endpoint or credential is unsuitable."""
    from app.product.extraction_provider import ExtractionConfiguration, ExtractionProviderError

    if type(configuration) is not ExtractionConfiguration:
        raise ExtractionProviderError("extraction_protocol_mismatch")
    endpoint, _, _ = _protocol(configuration.settings)
    if configuration.endpoint_kind != "remote_https" or configuration.base_url != endpoint:
        raise ExtractionProviderError("extraction_endpoint_mismatch")
    key = configuration.api_key
    if (type(key) is not str or not 1 <= len(key) <= 4096
            or any(ord(character) < 33 or ord(character) > 126 for character in key)):
        raise ExtractionProviderError("extraction_invalid_credential")


def request_headers(configuration):
    validate_configuration(configuration)
    return {"Content-Type": "application/json", "api-subscription-key": configuration.api_key}


def build_request(parsed, schema, settings):
    """Use the product prompt and typed schema, with model-specific reasoning off."""
    from app.product.extraction_provider import (
        ExtractionProviderError, _typed_response_schema, build_messages,
    )
    from app.product.extraction_models import DISCOVERY_PROMPT_VERSIONS

    endpoint, maximum_bytes, input_limit = _protocol(settings)
    try:
        body = {"model": settings.model, "messages": build_messages(parsed, schema, settings),
                "temperature": 0, "n": 1, "stream": False, "max_tokens": settings.max_output_tokens,
                "response_format": {"type": "json_schema", "json_schema": {
                    "name": "taffybop_extraction", "strict": True,
                    "schema": schema if settings.prompt_version in DISCOVERY_PROMPT_VERSIONS else _typed_response_schema(schema)}}}
        if settings.model == "sarvam-105b":
            body["reasoning_effort"] = None  # V1 explicitly requests reasoning off.
        # Omission is the Gemma V2 no-reasoning setting. This uses the same JSON
        # encoder as the product's httpx POST, not a character-count estimate.
        wire = httpx.Request("POST", endpoint + "/chat/completions", json=body).content
    except (TypeError, ValueError, RecursionError, UnicodeError):
        raise ExtractionProviderError("extraction_invalid_request") from None
    if len(wire) > maximum_bytes:
        raise ExtractionProviderError("extraction_request_limit")
    # Conservatively count each serialized UTF-8 byte plus framing. This is a
    # local rejection guard, not a hosted tokenizer or final-charge guarantee.
    if len(wire) + TOKEN_FRAMING_GUARD > input_limit:
        raise ExtractionProviderError("extraction_input_limit")
    return body


def _token(value):
    return value if type(value) is int and 0 <= value <= MAX_PUBLIC_TOKEN_COUNT else None


def decode_observation(raw: bytes, status: int, settings):
    """Retain raw bytes/known usage; reject incomplete or incompatible results."""
    from app.product.extraction_models import ExtractionUsage
    from app.product.extraction_provider import _json, decode_observation as decode_generic

    _, _, input_limit = _protocol(settings)
    observation = decode_generic(raw, status)
    try:
        data = _json(raw)
    except (ValueError, TypeError, AttributeError, RecursionError, UnicodeError):
        data = None
    usage = data.get("usage") if isinstance(data, dict) else None
    prompt = _token(usage.get("prompt_tokens")) if isinstance(usage, dict) else None
    completion = _token(usage.get("completion_tokens")) if isinstance(usage, dict) else None
    observation = replace(observation, usage=ExtractionUsage(input_tokens=prompt, output_tokens=completion))

    def failed(code):
        return replace(observation, output=None, error=code)

    if status != 200:
        code = {401: "extraction_invalid_credential", 403: "extraction_invalid_credential",
                402: "extraction_quota_exhausted", 413: "extraction_request_limit",
                429: "extraction_rate_limited"}.get(status, "extraction_provider_rejected")
        if status == 408 or 300 <= status < 400 or status >= 500:
            # The shared transport raises an ambiguous error for these before
            # reaching this decoder. Do not mislabel a direct decode as success.
            code = "extraction_provider_uncertain"
        return failed(code)
    # Output validity and usage certainty are separate. A complete HTTP envelope
    # may report exact bounded usage even when the model stops at its token cap.
    # Never estimate malformed envelopes, tools, refusals or unknown stop states.
    choices = data.get("choices") if isinstance(data, dict) else None
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        return observation
    choice = choices[0]
    message = choice.get("message")
    if (not isinstance(message, dict) or not isinstance(message.get("content"), str)
            or choice.get("finish_reason") not in ("stop", "length")
            or message.get("tool_calls") or message.get("function_call") or message.get("refusal")):
        return failed(observation.error or "extraction_incomplete_response")
    if observation.provider_model != settings.model:
        return failed("extraction_unexpected_model")
    if isinstance(usage, dict) and any(type(usage.get(key)) is int and usage[key] > MAX_PUBLIC_TOKEN_COUNT
                                       for key in ("prompt_tokens", "completion_tokens")):
        return failed("extraction_usage_limit")  # Exact excessive count remains in immutable raw bytes.
    if prompt is None or completion is None or prompt == 0 or completion == 0:
        return failed("extraction_usage_unknown")
    if ("total_tokens" in usage
            and _token(usage["total_tokens"]) != prompt + completion):
        return failed("extraction_usage_unknown")
    details = usage.get("completion_tokens_details")
    if details is not None and not isinstance(details, dict):
        return failed("extraction_usage_unknown")
    reasoning = details.get("reasoning_tokens") if details else None
    if reasoning is not None and _token(reasoning) is None:
        return failed("extraction_usage_unknown")
    traces = (message.get("reasoning_content"), message.get("reasoning"))
    if reasoning or any(trace.strip() if isinstance(trace, str) else bool(trace) for trace in traces):
        return failed("extraction_unexpected_reasoning")
    from app.product.extraction_provider_budget import MAX_LEDGER_TOKEN_COUNT, PRICE_VERSION, estimated_cost_inr
    if max(prompt, completion) > MAX_LEDGER_TOKEN_COUNT:
        # Preserve browser-safe reported integers in usage and exact raw bytes.
        # They exceed every model scope and cannot enter bounded SQL accounting.
        return failed("extraction_usage_limit")
    observation = replace(observation, usage=ExtractionUsage(input_tokens=prompt, output_tokens=completion,
        estimated_cost_inr=format(estimated_cost_inr(settings.model, prompt, completion), "f"),
        estimate_price_version=PRICE_VERSION))
    if prompt > input_limit or completion > settings.max_output_tokens:
        return failed("extraction_usage_limit")
    return observation
