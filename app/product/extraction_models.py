"""Immutable extraction/review wire records; unknown usage stays unknown."""

from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, StringConstraints, model_validator, model_serializer

from app.product.contracts import Artifact, Contract, Resource

DISCOVERY_PROMPT_VERSIONS = frozenset({"taffybop-discover/1", "taffybop-discover/2"})


class ExtractionSettings(Contract):
    provider: Literal["openai_compatible", "sarvam"] = "openai_compatible"
    model: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=200)]
    prompt_version: Literal["taffybop-extract/1", "taffybop-extract/2", "taffybop-discover/1", "taffybop-discover/2"] = "taffybop-extract/1"
    adapter_version: Literal["chat-json/1", "chat-json-schema/1", "chat-json-schema/2",
                             "sarvam-gemma4-text/1", "sarvam-105b-text/1"] = "chat-json/1"
    max_output_tokens: Annotated[int, Field(strict=True, ge=256, le=8192)] = 4096
    max_input_chars: Annotated[int, Field(strict=True, ge=1000, le=120000)] = 60000

    @model_validator(mode="after")
    def protocol(self):
        sarvam_adapters = {"gemma4": "sarvam-gemma4-text/1", "sarvam-105b": "sarvam-105b-text/1"}
        if self.provider == "sarvam":
            if (sarvam_adapters.get(self.model) != self.adapter_version
                    or self.prompt_version not in {"taffybop-extract/2", *DISCOVERY_PROMPT_VERSIONS} or self.max_output_tokens > 4096):
                raise ValueError("Sarvam extraction requires a pinned text protocol and output limit")
        elif self.adapter_version in sarvam_adapters.values():
            raise ValueError("Sarvam adapters require the Sarvam provider")
        elif self.prompt_version in DISCOVERY_PROMPT_VERSIONS:
            raise ValueError("Automatic discovery requires the pinned Sarvam protocol")
        return self


class ExtractionRequest(Contract):
    parse_result_id: UUID
    template_id: UUID
    template_version: Annotated[int, Field(strict=True, ge=1)]
    # A preference selects an already permitted server setting, never transport,
    # prompt, provider, input limits or a new spending authorization.
    model: Literal["gemma4", "sarvam-105b"] | None = None


class Evidence(Contract):
    page_number: Annotated[int, Field(strict=True, ge=1)]
    quote: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=2000)]


class ExtractedField(Contract):
    path: str
    value: Any = None
    status: Literal["found", "missing", "ambiguous", "invalid"]
    evidence: tuple[Evidence, ...] = ()
    issues: tuple[str, ...] = ()


class ExtractionUsage(Contract):
    input_tokens: Annotated[int, Field(strict=True, ge=0)] | None = None
    output_tokens: Annotated[int, Field(strict=True, ge=0)] | None = None
    cost_usd: Literal[None] = None
    # Reported-token estimate, never a reservation, exchange-rate conversion or invoice.
    estimated_cost_inr: Annotated[str, StringConstraints(strict=True, pattern=r"^(0|[1-9][0-9]*)(\.[0-9]{1,9})?$")] | None = None
    estimate_price_version: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=100)] | None = None
    billed_cost_inr: Literal[None] = None


class ExtractionRun(Resource):
    id: UUID
    document_id: UUID
    parse_result_id: UUID
    parse_sha256: str
    template_id: UUID | None
    template_version_id: UUID | None
    template_version: Annotated[int, Field(strict=True, ge=1)] | None
    purpose: Literal["template", "discovery"] = "template"
    status: Literal["queued", "extracting", "submission_unknown", "succeeded", "needs_review", "failed"]
    created_at: AwareDatetime
    updated_at: AwareDatetime
    model: str
    prompt_version: str
    settings: ExtractionSettings
    evidence_kind: Literal["simulation", "unverified"] = "unverified"
    values: dict[str, Any] | None = None
    fields: tuple[ExtractedField, ...] = ()
    issues: tuple[str, ...] = ()
    review_revision: Annotated[int, Field(strict=True, ge=0)] = 0
    raw_artifact: Artifact | None = None
    usage: ExtractionUsage = Field(default_factory=ExtractionUsage)
    provider_model: str | None = None

    @model_validator(mode="after")
    def template_binding(self):
        bindings = (self.template_id, self.template_version_id, self.template_version)
        if self.purpose == "template":
            if any(value is None for value in bindings) or self.settings.prompt_version in DISCOVERY_PROMPT_VERSIONS:
                raise ValueError("Template extraction requires a complete immutable template binding")
        elif (self.settings.prompt_version not in DISCOVERY_PROMPT_VERSIONS
              or any(value is None for value in bindings) and not all(value is None for value in bindings)
              or all(value is not None for value in bindings) and self.status not in {"succeeded", "needs_review"}):
            raise ValueError("Discovery requires its protocol and a complete generated output binding")
        return self

    @model_serializer(mode="wrap")
    def preserve_historical_shape(self, handler):
        value = handler(self)
        if self.purpose == "template":
            value.pop("purpose", None)
        return value


class ExtractionList(Resource):
    extractions: tuple[ExtractionRun, ...]
    next_cursor: str | None = None


class ReviewRequest(Contract):
    expected_revision: Annotated[int, Field(strict=True, ge=0)]
    values: dict[str, Any]
    approved: bool = Field(strict=True)


class ReviewRevision(Resource):
    id: UUID
    extraction_id: UUID
    revision: Annotated[int, Field(strict=True, ge=1)]
    values: dict[str, Any]
    approved: bool
    created_at: AwareDatetime


class ReviewList(Resource):
    reviews: tuple[ReviewRevision, ...]
