"""Durable finite extraction attempts, never a provider-invoice guarantee.

The envelope pins exact run IDs, model/prompt/settings, total input characters,
requested output-token ceilings and expiry. Input tokens and money remain
unknown until observed; no invented tokenizer, exchange rate or price is used.
Reservations never refund possible billed work. Actual live execution remains
separately closed while its provider/account conditions are unqualified.
"""

from typing import Annotated, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator
from psycopg.types.json import Jsonb

from app.product.contracts import Contract
from app.product.extraction_models import ExtractionSettings


class ExtractionAllowanceError(ValueError):
    pass


class ExtractionAllowance(Contract):
    id: UUID
    run_ids: Annotated[tuple[UUID, ...], Field(min_length=1, max_length=100)]
    settings: ExtractionSettings
    max_attempts: Annotated[int, Field(strict=True, ge=1, le=100)]
    max_input_chars: Annotated[int, Field(strict=True, ge=1, le=13000000)]
    max_output_tokens: Annotated[int, Field(strict=True, ge=1, le=819200)]
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def unique_runs(self) -> Self:
        if len(set(self.run_ids)) != len(self.run_ids):
            raise ValueError("Allowance run IDs must be unique")
        return self


def register_extraction_allowance(database, allowance: ExtractionAllowance):
    allowance = ExtractionAllowance.model_validate(allowance.model_dump())
    payload = allowance.model_dump(mode="json")
    with database.connect() as conn:
        rows = conn.execute("SELECT id,payload FROM product.extractions WHERE id=ANY(%s)", (list(allowance.run_ids),)).fetchall()
        if len(rows) != len(allowance.run_ids) or any(row["payload"]["settings"] != payload["settings"] for row in rows):
            raise ExtractionAllowanceError("Allowance runs must exist with exactly the pinned extraction settings.")
        conn.execute("INSERT INTO product.extraction_allowances(id,payload) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                     (allowance.id, Jsonb(payload)))
        existing = conn.execute("SELECT payload FROM product.extraction_allowances WHERE id=%s", (allowance.id,)).fetchone()
        if existing["payload"] != payload:
            raise ExtractionAllowanceError("An existing allowance cannot be changed or replenished.")


def reserve_extraction_attempt(conn, allowance: ExtractionAllowance, run, input_chars: int):
    """Reserve under the worker's same transaction before claim/dispatch."""
    stored = conn.execute("SELECT payload FROM product.extraction_allowances WHERE id=%s FOR UPDATE", (allowance.id,)).fetchone()
    if stored is None or stored["payload"] != allowance.model_dump(mode="json"):
        raise ExtractionAllowanceError("A matching immutable extraction allowance must be registered.")
    now = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
    if now >= allowance.expires_at:
        raise ExtractionAllowanceError("The extraction allowance has expired.")
    if run.id not in allowance.run_ids or run.settings != allowance.settings:
        raise ExtractionAllowanceError("The extraction is outside the finite allowance.")
    if type(input_chars) is not int or input_chars < 1:
        raise ExtractionAllowanceError("Input character reservation is invalid.")
    if conn.execute("SELECT 1 FROM product.extraction_allowance_reservations WHERE run_id=%s", (run.id,)).fetchone():
        raise ExtractionAllowanceError("An extraction attempt is already reserved; do not dispatch it again.")
    totals = conn.execute("""SELECT count(*) AS attempts,coalesce(sum(input_chars),0) AS input_chars,
        coalesce(sum(output_tokens),0) AS output_tokens FROM product.extraction_allowance_reservations WHERE allowance_id=%s""",
        (allowance.id,)).fetchone()
    if (totals["attempts"] + 1 > allowance.max_attempts
            or totals["input_chars"] + input_chars > allowance.max_input_chars
            or totals["output_tokens"] + run.settings.max_output_tokens > allowance.max_output_tokens):
        raise ExtractionAllowanceError("The extraction allowance has insufficient remaining capacity.")
    conn.execute("""INSERT INTO product.extraction_allowance_reservations(run_id,allowance_id,input_chars,output_tokens)
        VALUES (%s,%s,%s,%s)""", (run.id, allowance.id, input_chars, run.settings.max_output_tokens))


def extraction_allowance_summary(database, allowance):
    with database.connect() as conn:
        stored = conn.execute("SELECT payload FROM product.extraction_allowances WHERE id=%s", (allowance.id,)).fetchone()
        if stored is None or stored["payload"] != allowance.model_dump(mode="json"):
            raise ExtractionAllowanceError("A matching extraction allowance is not registered.")
        totals = conn.execute("""SELECT count(*) AS attempts,coalesce(sum(input_chars),0) AS input_chars,
            coalesce(sum(output_tokens),0) AS output_tokens FROM product.extraction_allowance_reservations WHERE allowance_id=%s""",
            (allowance.id,)).fetchone()
        return {"allowance_id": str(allowance.id), "reserved_attempts": totals["attempts"],
            "reserved_input_chars": totals["input_chars"], "reserved_output_tokens": totals["output_tokens"],
            "max_attempts": allowance.max_attempts, "max_input_chars": allowance.max_input_chars,
            "max_output_tokens": allowance.max_output_tokens, "expires_at": allowance.expires_at.isoformat(),
            "live_execution_enabled": False, "provider_cost_usd": None}
