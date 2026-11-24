"""Pure, offline implementation of the user's explicit model preference.

Known simple, usable text without image input prefers Sarvam 105B; complex or
image input prefers Gemma4. This is a user-configured rule, not an accuracy claim
or a classifier. Callers supply source facts and current, task-specific model
qualification/free eligibility. Unknown facts never establish either of those.

The result is only a recommendation. It cannot authorize execution, reserve
credits, dispatch, inspect credentials, retry, or fall back to another provider.
Gemini remains a comparison baseline and is intentionally absent from routing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType


SARVAM_105B = "sarvam-105b"
GEMMA4 = "gemma4"


@dataclass(frozen=True)
class ModelCapability:
    model: str
    input_modalities: frozenset[str]


CANDIDATES = MappingProxyType({
    SARVAM_105B: ModelCapability(SARVAM_105B, frozenset({"text"})),
    GEMMA4: ModelCapability(GEMMA4, frozenset({"text", "images"})),
})


@dataclass(frozen=True)
class RoutingSignals:
    """Facts for this request, not confidence scores or inferred document quality.

    input_kind='images' means actual image input or content requires visual
    reading; usable parsed text does not remove that requirement. 'text' means
    there is no such visual requirement; use 'unknown' when that is not known.
    images_available means verified page images are available if needed. A PDF
    preview can exist without requiring the image route. Merely having a PDF
    filename or regular-looking rows does not establish usable text or simple
    complexity. 'uncertain' means classification needs review.
    """

    input_kind: str
    parsed_text: str
    complexity: str
    images_available: bool

    def __post_init__(self):
        if (any(type(value) is not str for value in
                (self.input_kind, self.parsed_text, self.complexity))
                or self.input_kind not in {"text", "images", "unknown"}
                or self.parsed_text not in {"usable", "missing", "unusable", "unknown"}
                or self.complexity not in {"simple", "complex", "uncertain", "unknown"}
                or type(self.images_available) is not bool):
            raise ValueError("invalid_routing_signals")


@dataclass(frozen=True)
class RoutingPolicy:
    """Explicit current inputs; no model is eligible by default.

    qualified_models means evaluated for this request's task/schema/category,
    not merely API-accessible. free_eligible_models must describe verified current
    free eligibility. These supplied facts are not themselves execution permits.
    Sets must be immutable; unsupported models cannot expand the candidate list.
    """

    enabled: bool = False
    allowed_models: frozenset[str] = frozenset()
    qualified_models: frozenset[str] = frozenset()
    free_eligible_models: frozenset[str] = frozenset()

    def __post_init__(self):
        if type(self.enabled) is not bool:
            raise ValueError("invalid_routing_policy")
        for models in (self.allowed_models, self.qualified_models, self.free_eligible_models):
            if type(models) is not frozenset or not models <= CANDIDATES.keys():
                raise ValueError("invalid_routing_models")


@dataclass(frozen=True)
class RoutingPlan:
    decision: str
    recommended_model: str | None
    input_modality: str | None
    reason_codes: tuple[str, ...]
    execution_authorized: bool = field(default=False, init=False)


def plan_route(signals: RoutingSignals, policy: RoutingPolicy) -> RoutingPlan:
    """Recommend the pinned route, then separately report eligibility blockers.

    A blocked preferred model never triggers a replacement. Missing/unusable
    text can propose the vision route only when verified images are available.
    Complex text can use Gemma4's text input without inventing an image payload.
    """
    if type(signals) is not RoutingSignals or type(policy) is not RoutingPolicy:
        raise ValueError("invalid_routing_input")

    unknown = []
    if signals.input_kind == "unknown":
        unknown.append("input_kind_unknown")
    if signals.complexity in {"unknown", "uncertain"}:
        unknown.append("complexity_requires_review")
    # A known image request does not depend on the availability of parsed text.
    if signals.input_kind != "images" and signals.parsed_text == "unknown":
        unknown.append("parsed_text_unknown")
    if unknown:
        return RoutingPlan("needs_review", None, None, tuple(unknown))

    if signals.input_kind == "images":
        model, modality, reasons = GEMMA4, "images", ["image_input_prefers_gemma4"]
    elif signals.parsed_text in {"missing", "unusable"}:
        model, modality, reasons = GEMMA4, "images", ["parsed_text_requires_vision"]
    elif signals.complexity == "complex":
        model, modality, reasons = GEMMA4, "text", ["complex_input_prefers_gemma4"]
    else:
        model, modality, reasons = SARVAM_105B, "text", ["simple_usable_text_prefers_105b"]

    blockers = []
    if modality == "images" and not signals.images_available:
        blockers.append("verified_images_unavailable")
    if modality not in CANDIDATES[model].input_modalities:
        blockers.append("model_modality_unsupported")
    if not policy.enabled:
        blockers.append("routing_disabled")
    if model not in policy.allowed_models:
        blockers.append("model_not_allowlisted")
    if model not in policy.qualified_models:
        blockers.append("model_not_qualified_for_task")
    if model not in policy.free_eligible_models:
        blockers.append("verified_free_eligibility_unavailable")
    return RoutingPlan("blocked" if blockers else "proposed", model, modality,
                       tuple(reasons + blockers))
