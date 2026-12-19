"""Template resources behind the product boundary's server-derived owner."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import ValidationError
from starlette.responses import JSONResponse

from app.product.repository import ResourceNotFound
from app.product.retention import ResourceLimitError
from app.product.templates import (
    InvalidTemplateCursor, TemplateConflict, TemplateInput, TemplateRepository, TemplateUpdate,
)


def _error(status, code, message):
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status,
                        headers={"Cache-Control": "no-store"})


class TemplateRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def safe_handle(request):
            try:
                allowed = {"limit", "cursor"} if request.method == "GET" and (
                    request.url.path == "/v2/templates" or request.url.path.endswith("/versions")) else set()
                if any(name not in allowed for name in request.query_params):
                    return _error(422, "invalid_request", "The request is invalid.")
                return await handle(request)
            except ResourceNotFound:
                return _error(404, "resource_not_found", "Resource not found.")
            except TemplateConflict as exc:
                return _error(409, "template_version_conflict", str(exc))
            except ResourceLimitError as exc:
                return _error(409, exc.code, exc.message)
            except InvalidTemplateCursor:
                return _error(422, "invalid_cursor", "The template cursor is invalid.")
            except (RequestValidationError, ValidationError):
                return _error(422, "invalid_template", "Provide a valid template with a supported extraction schema.")
        return safe_handle


router = APIRouter(prefix="/v2/templates", tags=["templates"], route_class=TemplateRoute)


def _repository(request):
    product = request.app.state.product_api_service.repository
    return TemplateRepository(product.database, enforce_resource_limits=product.enforce_resource_limits)


def _owner(request):
    return request.scope["product_owner"]


def _response(value, status=200):
    return JSONResponse(value.model_dump(mode="json"), status_code=status,
                        headers={"Cache-Control": "no-store"})


@router.post("", status_code=201)
def create_template(body: TemplateInput, request: Request):
    return _response(_repository(request).create(_owner(request), body), 201)


@router.get("")
def list_templates(request: Request, limit: Annotated[int, Query(ge=1, le=100)] = 25,
                   cursor: Annotated[str | None, Query(max_length=2048)] = None):
    return _response(_repository(request).list(_owner(request), limit=limit, cursor=cursor))


@router.get("/{template_id}")
def get_template(template_id: UUID, request: Request):
    return _response(_repository(request).get(_owner(request), template_id))


@router.post("/{template_id}/versions", status_code=201)
def update_template(template_id: UUID, body: TemplateUpdate, request: Request):
    return _response(_repository(request).update(_owner(request), template_id, body), 201)


@router.get("/{template_id}/versions")
def list_versions(template_id: UUID, request: Request, limit: Annotated[int, Query(ge=1, le=100)] = 25,
                  cursor: Annotated[str | None, Query(max_length=2048)] = None):
    return _response(_repository(request).versions(_owner(request), template_id, limit=limit, cursor=cursor))


@router.get("/{template_id}/versions/{version}")
def get_version(template_id: UUID, version: Annotated[int, Path(ge=1)], request: Request):
    return _response(_repository(request).get(_owner(request), template_id, version))


@router.delete("/{template_id}", status_code=204)
def archive_template(template_id: UUID, request: Request):
    _repository(request).archive(_owner(request), template_id)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
