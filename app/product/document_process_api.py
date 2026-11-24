"""Owned automatic-process routes; GET never queues or advances provider work."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import ValidationError

from app.product.api import _error, _owner, _operational_runtime, _response, _service
from app.product.document_processes import DocumentProcessRepository, ProcessRequest
from app.product.extraction_repository import ExtractionConflict
from app.product.extraction_provider import ExtractionProviderError
from app.product.repository import IdempotencyConflict, ResourceNotFound
from app.product.retention import ResourceLimitError


class ProcessRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()
        async def safe(request):
            try:
                allowed = {"document_id"} if request.url.path == "/v2/document-processes" else set()
                if any(key not in allowed for key in request.query_params):
                    return _error(422, "invalid_request", "The request is invalid.")
                return await handle(request)
            except ResourceNotFound:
                return _error(404, "resource_not_found", "Resource not found.")
            except IdempotencyConflict:
                return _error(409, "idempotency_conflict", "The key already identifies different processing input.")
            except ExtractionConflict as exc:
                return _error(409, "process_conflict", str(exc))
            except ResourceLimitError as exc:
                return _error(429, exc.code, exc.message)
            except ExtractionProviderError as exc:
                return _error(422, exc.code, "The document exceeds the configured extraction limits.")
            except (RequestValidationError, ValidationError, ValueError):
                return _error(422, "invalid_request", "Provide a valid processing request.")
        return safe


router = APIRouter(prefix="/v2", tags=["document-processes"], route_class=ProcessRoute)


def _repository(request):
    return DocumentProcessRepository(_service(request).repository)


@router.get("/document-processes/config")
def config(request: Request):
    runtime = _operational_runtime(request)
    status = runtime.policy_status("sarvam") if runtime else {}
    enabled = bool(status.get("enabled"))
    reason = ("Extraction is paused for all documents and both models (Gemma and 105B) while an earlier request is checked. You can still open saved results and edit schemas."
              if status.get("halt_reason") else "Automatic processing is unavailable in this workspace.")
    return {"schema_version": "2.0", "enabled": enabled,
            "disabled_reason": None if enabled else reason,
            "available_models": ["gemma4", "sarvam-105b"] if runtime else []}


@router.post("/documents/{document_id}/process", status_code=202)
def process(document_id: UUID, body: ProcessRequest, request: Request,
            idempotency_key: Annotated[str, Header(min_length=1, max_length=128)]):
    if (request.scope.get("product_auth_kind") == "api_key"
            and not {"read", "write"} <= request.scope.get("product_scopes", frozenset())):
        return _error(403, "insufficient_scope", "Processing requires read and write scopes.")
    if any(not 32 <= ord(c) <= 126 for c in idempotency_key):
        return _error(422, "invalid_request", "The request is invalid.")
    product, owner = _service(request).repository, _owner(request)
    document = product.get_document(owner, document_id)
    runtime = _operational_runtime(request)
    if runtime is None or not product.enforce_customer_quotas:
        return _error(503, "process_unavailable", "Automatic processing is unavailable in this workspace.")
    repository = _repository(request)
    # Reopening an accepted same-key request never requires new provider capacity.
    with product.database.connect() as conn:
        previous = conn.execute("SELECT document_id,request,payload FROM product.document_processes WHERE owner_key=%s AND idempotency_key=%s",
                                (owner, idempotency_key)).fetchone()
    if previous:
        if previous["document_id"] != document_id or previous["request"]["input"] != body.model_dump(mode="json"):
            raise IdempotencyConflict()
        return _response(repository.get(owner, UUID(previous["payload"]["id"])), status=202)
    if not runtime.policy_status("sarvam")["enabled"]:
        return _error(503, "process_unavailable", "The extraction service is temporarily unavailable.")
    settings = None
    if body.parse_result_id is None:
        admission = runtime.parse_admission(owner)
        if admission is None:
            return _error(503, "live_parse_unavailable", runtime.parse_disabled_reason())
        settings = admission.settings[0]
        if document.page_count > settings.max_pages:
            return _error(422, "parse_page_limit", "This document exceeds the configured parsing page limit.")
        settings = settings.model_copy(update={"max_pages": document.page_count})
    result = repository.create(owner, document_id, body, idempotency_key, parse_settings=settings)
    runtime.wake()
    return _response(result, status=202)


@router.get("/document-processes")
def history(request: Request, document_id: UUID):
    records = _repository(request).list(_owner(request), document_id)
    return {"schema_version": "2.0", "processes": [item.model_dump(mode="json") for item in records], "next_cursor": None}


@router.get("/document-processes/{process_id}")
def get_process(process_id: UUID, request: Request):
    return _response(_repository(request).get(_owner(request), process_id))
