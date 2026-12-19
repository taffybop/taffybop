"""Shared API, public UI and probes. Importing this module never starts a local app."""

from collections.abc import Callable

from fastapi import FastAPI
from starlette.responses import JSONResponse

from app.product.observability import RequestTelemetry
from app.ui import register_public_routes


def build_product_app(configure: Callable[[FastAPI], None], *, public_docs: bool = True) -> FastAPI:
    application = FastAPI(title="TaffyBop product API", version="2.0",
                          openapi_url="/openapi.json" if public_docs else None,
                          description="Owned documents, immutable templates, asynchronous processing and reviewed extraction.")
    configure(application)

    @application.get("/readyz", include_in_schema=False)
    def ready():
        # Separate dependency readiness from process liveness. Do not disclose
        # configuration, document metadata or driver errors in this public probe.
        service = application.state.product_api_service
        try:
            if service is None or service.repository.deletion_ledger is None:
                raise RuntimeError("Product is not configured")
            repository = service.repository
            repository.deletion_ledger.require_ready()
            repository.storage.check_ready()
            with repository.database.connect() as connection:
                connection.execute("SET LOCAL statement_timeout = '2s'")
                identity = connection.execute("SELECT ledger_id FROM product.deletion_ledger_binding WHERE singleton").fetchone()
                if not identity or identity["ledger_id"] != repository.deletion_ledger.identity:
                    raise RuntimeError("Deletion ledger mismatch")
            return JSONResponse({"status": "ready"}, headers={"Cache-Control": "no-store"})
        except Exception:
            return JSONResponse({"status": "unavailable"}, status_code=503,
                                headers={"Cache-Control": "no-store"})

    register_public_routes(application)
    application.add_middleware(RequestTelemetry)
    return application
