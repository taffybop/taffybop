"""Lean product entry point: no legacy submitter or local OCR initialization.

Run migrations explicitly before startup. Authentication, ownership, admission,
and live-provider gates are identical to the integrated development application.
"""

from fastapi import FastAPI
from starlette.responses import JSONResponse

from app.product.api import ParseAdmission, configure_product_api
from app.product.extraction_admission import ExtractionAdmission
from app.product.observability import RequestTelemetry
from app.ui import register_public_routes


def create_product_app(*, parse_admission: ParseAdmission | None = None,
                       extraction_admission: ExtractionAdmission | None = None) -> FastAPI:
    application = FastAPI(title="TaffyBop product API", version="2.0",
                          description="Owned documents, immutable templates, asynchronous processing and reviewed extraction.")
    configure_product_api(application, parse_admission=parse_admission)
    application.state.product_extraction_admission = extraction_admission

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


app = create_product_app()
