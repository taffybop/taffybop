"""Lean product entry point: no legacy submitter or local OCR initialization.

Run migrations explicitly before startup. Authentication, ownership, admission,
and live-provider gates are identical to the integrated development application.
"""

from fastapi import FastAPI

from app.product.api import ParseAdmission, configure_product_api
from app.product.application import build_product_app
from app.product.extraction_admission import ExtractionAdmission


def create_product_app(*, parse_admission: ParseAdmission | None = None,
                       extraction_admission: ExtractionAdmission | None = None) -> FastAPI:
    def configure(application):
        configure_product_api(application, parse_admission=parse_admission)
        application.state.product_extraction_admission = extraction_admission

    return build_product_app(configure)


app = create_product_app()
