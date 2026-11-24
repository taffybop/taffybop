"""Owned extraction resources; provider dispatch happens only in the worker."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import ValidationError
from starlette.responses import JSONResponse

from app.product.extraction_admission import resolve_extraction_admission
from app.product.extraction_models import ExtractionRequest, ReviewRequest
from app.product.extraction_provider import ExtractionConfiguration, ExtractionProviderError
from app.product.extraction_repository import ExtractionConflict, ExtractionRepository
from app.product.extraction_validation import InvalidExtraction
from app.product.repository import IdempotencyConflict, ResourceNotFound
from app.product.quotas import QuotaError


def _error(status, code, message):
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status,
                        headers={"Cache-Control": "no-store"})


class ExtractionRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()
        async def safe_handle(request):
            try:
                allowed = {"document_id", "limit", "cursor"} if request.method == "GET" and request.url.path == "/v2/extractions" else (
                    {"format", "revision"} if request.method == "GET" and request.url.path.endswith("/export") else (
                        {"parse_result_id"} if request.method == "GET" and request.url.path == "/v2/extractions/config" else set()))
                if any(name not in allowed for name in request.query_params):
                    return _error(422, "invalid_request", "The request is invalid.")
                return await handle(request)
            except ResourceNotFound:
                return _error(404, "resource_not_found", "Resource not found.")
            except IdempotencyConflict:
                return _error(409, "idempotency_conflict", "The idempotency key already identifies different extraction input.")
            except ExtractionConflict as exc:
                return _error(409, "extraction_conflict", str(exc))
            except QuotaError as exc:
                return _error(429, exc.code, exc.message)
            except ExtractionProviderError as exc:
                return _error(422, exc.code, "The saved parse cannot be used within the configured extraction limits.")
            except InvalidExtraction as exc:
                return _error(422, "invalid_extraction", str(exc))
            except (RequestValidationError, ValidationError, ValueError):
                return _error(422, "invalid_request", "Provide a valid extraction request.")
        return safe_handle


router = APIRouter(prefix="/v2/extractions", tags=["extractions"], route_class=ExtractionRoute)


def _repository(request):
    return ExtractionRepository(request.app.state.product_api_service.repository)


def _owner(request):
    return request.scope["product_owner"]


def _configuration(request):
    return getattr(request.app.state, "product_extraction_configuration", None) or ExtractionConfiguration.from_env()


def _admitted_route(request, parse_result_id, selected_model=None):
    from app.product.api import _operational_runtime
    operational = _operational_runtime(request)
    if operational is not None:
        return operational.extraction_route(request.app.state.product_api_service.repository,
                                             _owner(request), parse_result_id, selected_model)
    admission = getattr(request.app.state, "product_extraction_admission", None)
    if admission is None:
        return None
    return resolve_extraction_admission(admission, request.app.state.product_api_service.repository,
                                       _owner(request), parse_result_id, selected_model)


def _response(value, status=200):
    return JSONResponse(value.model_dump(mode="json"), status_code=status, headers={"Cache-Control": "no-store"})


@router.get("/config")
def configuration(request: Request, parse_result_id: UUID | None = None):
    route = _admitted_route(request, parse_result_id)
    if route is not None:
        return JSONResponse(route.public(), headers={"Cache-Control": "no-store"})
    value = _configuration(request)
    model = value.settings.model if value.settings and value.settings.model in {"gemma4", "sarvam-105b"} else None
    return {"schema_version": "2.0", "enabled": value.enabled,
            "disabled_reason": value.disabled_reason or None,
            "available_models": [model] if model else [], "selected_model": model}


@router.post("", status_code=202)
def enqueue_extraction(body: ExtractionRequest, request: Request,
                       idempotency_key: Annotated[str, Header(min_length=1, max_length=128)]):
    # This mutation also returns a readable snapshot, including values on a
    # completed idempotent replay. Trust only the already verified principal.
    if (request.scope.get("product_auth_kind") == "api_key"
            and not {"read", "write"} <= request.scope.get("product_scopes", frozenset())):
        return _error(403, "insufficient_scope", "Extraction submission requires read and write scopes.")
    route = _admitted_route(request, body.parse_result_id, body.model)
    if route is not None:
        if route.readiness != "ready" or route.settings is None:
            return _error(422 if route.reason_code == "model_not_available" else 503, route.reason_code, route.reason)
        settings = route.settings
    else:
        config = _configuration(request)
        if not config.enabled or config.settings is None:
            return _error(503, "extraction_unavailable", config.disabled_reason)
        settings = config.settings
        if body.model is not None and body.model != settings.model:
            return _error(422, "model_not_available", "The selected model is not configured for extraction.")
    run = _repository(request).enqueue(_owner(request), body, settings, idempotency_key)
    from app.product.api import _operational_runtime
    operational = _operational_runtime(request)
    if operational is not None:
        operational.wake()
    return _response(run, 202)


@router.get("")
def list_extractions(request: Request, document_id: UUID | None = None,
                     limit: Annotated[int, Query(ge=1, le=100)] = 25,
                     cursor: Annotated[str | None, Query(max_length=2048)] = None):
    return _response(_repository(request).list(_owner(request), document_id=document_id, limit=limit, cursor=cursor))


@router.get("/{extraction_id}")
def get_extraction(extraction_id: UUID, request: Request):
    return _response(_repository(request).get(_owner(request), extraction_id))


@router.get("/{extraction_id}/reviews")
def list_reviews(extraction_id: UUID, request: Request):
    return _response(_repository(request).reviews(_owner(request), extraction_id))


@router.post("/{extraction_id}/reviews", status_code=201)
def review_extraction(extraction_id: UUID, body: ReviewRequest, request: Request):
    return _response(_repository(request).review(_owner(request), extraction_id, body), 201)


@router.get("/{extraction_id}/export")
def export_extraction(extraction_id: UUID, request: Request,
                      format: Literal["json", "csv"] = "json", revision: Annotated[str, Query(max_length=30)] = "original"):
    data, media_type = _repository(request).export(_owner(request), extraction_id, format=format, revision=revision)
    return Response(data, media_type=media_type, headers={"Cache-Control": "no-store",
        "Content-Disposition": f'attachment; filename="extraction-{extraction_id}-{revision}.{format}"'})


@router.get("/{extraction_id}/raw")
def raw_extraction(extraction_id: UUID, request: Request):
    repo = _repository(request)
    run = repo.get(_owner(request), extraction_id)
    if run.raw_artifact is None:
        raise ResourceNotFound()
    raw = repo.product.read_artifact(_owner(request), run.raw_artifact.id)
    return Response(raw, media_type="application/json", headers={"Cache-Control": "no-store",
        "X-TaffyBop-Evidence": run.evidence_kind,
        "Content-Disposition": f'attachment; filename="extraction-{extraction_id}-raw.json"'})
