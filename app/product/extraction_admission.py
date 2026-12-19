"""Finite, server-owned extraction staging and transparent pilot routing.

An approved source hash supplies known classification; this is not an automatic
classifier or evidence of model quality. Queue admission never grants transport
permission. The separately qualified worker still owns provider authorization.
"""

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, StringConstraints, field_validator, model_validator

from app.product.contracts import Contract, SHA256
from app.product.extraction_models import ExtractionSettings
from app.product.extraction_provider import ExtractionProviderError, build_messages
from app.product.repository import ProductRepository


class ExtractionSourceClassification(Contract):
    source_sha256: SHA256
    classification: Literal["simple", "complex", "visual"]
    # Image origin alone does not require the extraction model to inspect
    # pixels: saved LlamaParse text can suffice for a known text-only task.
    visual_required: Annotated[bool, Field(strict=True)] = False


class ExtractionAdmission(Contract):
    """Immutable owner/source/settings/expiry scope, injected by server assembly."""

    owners: Annotated[frozenset[Annotated[str, StringConstraints(strict=True, min_length=1, max_length=200)]],
                      Field(min_length=1, max_length=100)]
    sources: Annotated[tuple[ExtractionSourceClassification, ...], Field(min_length=1, max_length=100)]
    settings: Annotated[tuple[ExtractionSettings, ...], Field(min_length=1, max_length=2)]
    expires_at: AwareDatetime

    @field_validator("owners")
    @classmethod
    def valid_owners(cls, owners):
        if any(not owner.isprintable() for owner in owners):
            raise ValueError("Invalid server principal")
        return owners

    @model_validator(mode="after")
    def pinned_sources_and_settings(self):
        if len({source.source_sha256 for source in self.sources}) != len(self.sources):
            raise ValueError("Each source must have one known classification")
        if len({setting.model for setting in self.settings}) != len(self.settings):
            raise ValueError("Each model must have one pinned setting")
        for setting in self.settings:
            # Revalidate nested values too; neither model_construct nor a
            # legacy generic model is an admission escape hatch.
            checked = ExtractionSettings.model_validate(setting.model_dump())
            if checked.provider != "sarvam":
                raise ValueError("The pilot admits only pinned Sarvam settings")
        return self


@dataclass(frozen=True)
class ExtractionReadiness:
    readiness: Literal["ready", "blocked", "needs_review"]
    reason_code: str
    reason: str
    recommended_model: Literal["gemma4", "sarvam-105b"] | None = None
    available_models: tuple[Literal["gemma4", "sarvam-105b"], ...] = ()
    selected_model: Literal["gemma4", "sarvam-105b"] | None = None
    modality: Literal["text", "images"] | None = None
    classification: Literal["simple", "complex", "visual"] | None = None
    settings: ExtractionSettings | None = None
    expires_at: datetime | None = None

    def public(self) -> dict:
        return {"schema_version": "2.0", "enabled": self.readiness == "ready",
                "disabled_reason": None if self.readiness == "ready" else self.reason,
                "readiness": self.readiness, "reason_code": self.reason_code,
                "reason": self.reason, "recommended_model": self.recommended_model,
                "available_models": list(self.available_models), "selected_model": self.selected_model,
                "modality": self.modality, "classification": self.classification,
                "classification_source": "server_known_source" if self.classification else None,
                "execution_authorized": False,
                "expires_at": self.expires_at.isoformat() if self.expires_at else None}


def resolve_extraction_admission(admission: ExtractionAdmission, repository: ProductRepository,
                                 owner: str, parse_result_id: UUID | None,
                                 selected_model: Literal["gemma4", "sarvam-105b"] | None = None) -> ExtractionReadiness:
    """Resolve saved owner-scoped facts for both config and POST; no dispatch."""
    # Server injection is validated afresh so constructed/copied instances do
    # not bypass pinning or mutate the effective scope.
    admission = ExtractionAdmission.model_validate(admission.model_dump())
    return replace(_resolve(admission, repository, owner, parse_result_id, selected_model), expires_at=admission.expires_at)


def _resolve(admission: ExtractionAdmission, repository: ProductRepository,
             owner: str, parse_result_id: UUID | None,
             selected_model: Literal["gemma4", "sarvam-105b"] | None) -> ExtractionReadiness:
    # Resolve supplied IDs even for a closed scope. Foreign, missing, deleted,
    # or expired resources retain the same owner-scoped 404 behavior as reads.
    parsed = repository.get_parse_result(owner, parse_result_id) if parse_result_id else None
    document = repository.get_document(owner, parsed.document_id) if parsed else None
    if owner not in admission.owners:
        return ExtractionReadiness("blocked", "owner_out_of_scope", "Extraction is not enabled for this account.")
    available = tuple(setting.model for setting in admission.settings)
    source = next((item for item in admission.sources if document and item.source_sha256 == document.source.sha256), None)
    route = {"available_models": available}
    if source is not None:
        visual = source.visual_required or source.classification == "visual"
        model = "gemma4" if (visual or source.classification == "complex"
                            or document.source.media_type.startswith("image/")) else "sarvam-105b"
        selected = selected_model if selected_model is not None else model
        route.update(recommended_model=model, selected_model=selected if selected in available else None,
                     modality="images" if visual else "text", classification=source.classification)
    if datetime.now(timezone.utc) >= admission.expires_at:
        return ExtractionReadiness("blocked", "admission_expired", "The finite extraction pilot has expired.", **route)
    if not repository.enforce_customer_quotas:
        return ExtractionReadiness("blocked", "customer_limits_unavailable", "Customer usage limits must be enabled before extraction.", **route)
    if parsed is None:
        return ExtractionReadiness("blocked", "select_parse", "Select a saved parse to check extraction readiness.", **route)
    if source is None:
        return ExtractionReadiness("needs_review", "source_classification_required",
                                   "This source needs an approved classification before extraction.", **route)
    if visual:
        return ExtractionReadiness("blocked", "image_adapter_unavailable",
            "This task requires reading images. The product image extraction adapter is not available yet.", **route)
    settings = next((item for item in admission.settings if item.model == selected), None)
    if settings is None:
        if selected_model is not None:
            return ExtractionReadiness("blocked", "model_not_available", "The selected model is not allowed for this extraction scope.", **route)
        return ExtractionReadiness("blocked", "model_out_of_scope", "The recommended model is not enabled for this finite pilot.", **route)
    # Config has no template selection. Check the smallest schema envelope now;
    # enqueue repeats the check with the exact immutable selected template.
    try:
        build_messages(parsed, {"type": "object", "properties": {}}, settings)
    except ExtractionProviderError as exc:
        return ExtractionReadiness("blocked", exc.code,
            "The saved parse has no usable text or exceeds the extraction input limit.", **route)
    reason_code = "simple_saved_text" if model == "sarvam-105b" else (
        "image_origin_saved_text" if document.source.media_type.startswith("image/") else "complex_saved_text")
    reason = {
        "simple_saved_text": "Sarvam 105B is recommended for this classified simple document using saved parsed text.",
        "complex_saved_text": "Gemma is recommended for this classified complex document using saved parsed text.",
        "image_origin_saved_text": "Gemma is recommended because this source is an image; this run uses its saved parsed text, not the image itself.",
    }[reason_code]
    return ExtractionReadiness("ready", reason_code,
        reason + " This limited test checks the template and usage limits when you run.",
        settings=settings, **route)
