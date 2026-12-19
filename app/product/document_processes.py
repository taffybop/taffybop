"""Durable one-action parse/discovery coordinator; advancement performs no HTTP.

Child submission uses deterministic idempotency keys before compare-and-set
linkage. No outer process/owner lock is held while child repositories transact.
An interrupted coordinator therefore reopens the same child instead of creating
another provider attempt. Only the existing qualified workers dispatch HTTP.
"""
from datetime import datetime, timezone
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field
from psycopg.types.json import Jsonb

from app.product.contracts import Contract, Resource, ParseSettings
from app.product.extraction_models import ExtractionSettings
from app.product.repository import IdempotencyConflict, ResourceNotFound, _owner
from app.product.extraction_repository import ExtractionRepository, ExtractionConflict
from app.product.discovery_repository import enqueue_discovery, output_link
from app.product.extraction_provider import ExtractionProviderError
from app.product.retention import ResourceLimitError
from app.product.quotas import QuotaError


TERMINAL = {"succeeded", "needs_review", "failed"}


class ProcessRequest(Contract):
    model: Literal["gemma4", "sarvam-105b"]
    parse_result_id: UUID | None = None


class DocumentProcess(Resource):
    id: UUID
    document_id: UUID
    model: Literal["gemma4", "sarvam-105b"]
    status: Literal["queued", "parsing", "extracting", "submission_unknown", "succeeded", "needs_review", "failed"]
    stage: Literal["parse", "extract", "complete"]
    created_at: AwareDatetime
    updated_at: AwareDatetime
    parse_job_id: UUID | None = None
    parse_result_id: UUID | None = None
    extraction_id: UUID | None = None
    template_id: UUID | None = None
    template_version: Annotated[int, Field(strict=True, ge=1)] | None = None
    issues: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    raw_available: bool = False


def discovery_settings(model):
    from app.product.operational_runtime import EXTRACTION_SETTINGS
    from app.product.discovery import LATEST_PROMPT_VERSION
    setting = next((value for value in EXTRACTION_SETTINGS if value.model == model), None)
    if setting is None:
        raise ValueError("Unsupported extraction model")
    return ExtractionSettings.model_validate({**setting.model_dump(), "prompt_version": LATEST_PROMPT_VERSION})


class DocumentProcessRepository:
    def __init__(self, product):
        self.product, self.database = product, product.database

    def create(self, owner, document_id, request, key, *, parse_settings=None):
        owner = _owner(owner)
        request = ProcessRequest.model_validate(request.model_dump())
        if (not isinstance(key, str) or not 1 <= len(key) <= 128
                or any(not 32 <= ord(c) <= 126 for c in key)):
            raise ValueError("Invalid idempotency key")
        settings = discovery_settings(request.model)
        parsed = self.product.get_parse_result(owner, request.parse_result_id) if request.parse_result_id else None
        if parsed and parsed.document_id != document_id:
            raise ResourceNotFound()
        if parsed:
            from app.product.discovery import messages
            messages(parsed, settings)
        elif parse_settings is None:
            raise ValueError("A pinned parse setting is required")
        with self.database.connect() as conn:
            conn.execute("SELECT 1 FROM product.owners WHERE owner_key=%s FOR UPDATE", (owner,))
            self.product._document(conn, owner, document_id, lock=True)
            row = conn.execute("SELECT * FROM product.document_processes WHERE owner_key=%s AND idempotency_key=%s",
                               (owner, key)).fetchone()
            body = request.model_dump(mode="json")
            if row:
                if row["document_id"] != document_id or row["request"]["input"] != body:
                    raise IdempotencyConflict("The process input changed")
                return self._public(conn, row["payload"])
            count = conn.execute("""SELECT count(*) AS n FROM product.document_processes WHERE owner_key=%s
                AND payload->>'status' NOT IN ('succeeded','needs_review','failed')
                AND NOT product.extraction_disconnect_resolved((payload->>'extraction_id')::uuid)""", (owner,)).fetchone()["n"]
            if count >= 2:
                raise ExtractionConflict("At most two automatic processes may be pending per account.")
            if self.product.enforce_resource_limits:
                from app.product.retention import admit_template
                admit_template(conn, owner)
            now = datetime.now(timezone.utc)
            process = DocumentProcess(id=uuid4(), document_id=document_id, model=request.model,
                status="queued", stage="extract" if parsed else "parse", created_at=now, updated_at=now,
                parse_result_id=parsed.id if parsed else None, parse_job_id=parsed.job_id if parsed else None)
            intent = {"input": body, "extraction_settings": settings.model_dump(mode="json"),
                      "parse_settings": parse_settings.model_dump(mode="json") if parse_settings else None}
            conn.execute("""INSERT INTO product.document_processes(id,owner_key,document_id,idempotency_key,request,payload)
                VALUES(%s,%s,%s,%s,%s,%s)""", (process.id, owner, document_id, key, Jsonb(intent),
                Jsonb(process.model_dump(mode="json"))))
            return process

    def get(self, owner, identity):
        with self.database.connect() as conn:
            row = conn.execute("SELECT * FROM product.document_processes WHERE owner_key=%s AND id=%s",
                               (_owner(owner), identity)).fetchone()
            if row is None:
                raise ResourceNotFound()
            self.product._document(conn, owner, row["document_id"])
            return self._public(conn, row["payload"])

    @staticmethod
    def _public(conn, payload):
        from app.product.operational_disconnect_reconciliation import resolved_payload
        shown = resolved_payload(conn, payload, payload.get("extraction_id"))
        if shown is not payload:
            shown = {**shown, "stage": "complete"}
        return DocumentProcess.model_validate(shown)

    def list(self, owner, document_id):
        with self.database.connect() as conn:
            self.product._document(conn, _owner(owner), document_id)
            rows = conn.execute("""SELECT payload FROM product.document_processes WHERE owner_key=%s AND document_id=%s
                ORDER BY (payload->>'created_at')::timestamptz DESC,id DESC LIMIT 100""", (owner, document_id)).fetchall()
            return tuple(self._public(conn, row["payload"]) for row in rows)

    def _update(self, row, **changes):
        current = DocumentProcess.model_validate(row["payload"])
        if all(getattr(current, name) == value for name, value in changes.items()):
            return False
        updated = DocumentProcess.model_validate({**row["payload"], **changes, "updated_at": datetime.now(timezone.utc)})
        with self.database.connect() as conn:
            result = conn.execute("""UPDATE product.document_processes SET payload=%s
                WHERE id=%s AND owner_key=%s AND payload=%s""", (Jsonb(updated.model_dump(mode="json")),
                row["id"], row["owner_key"], Jsonb(row["payload"])))
            return result.rowcount == 1

    def advance(self, *, limit=25, process_id: UUID | None = None):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Invalid process batch")
        if process_id is not None and not isinstance(process_id, UUID):
            raise ValueError("Invalid process identity")
        with self.database.connect() as conn:
            rows = conn.execute("""SELECT p.* FROM product.document_processes p
                JOIN product.documents d ON (d.owner_key,d.id)=(p.owner_key,p.document_id)
                LEFT JOIN product.jobs j ON j.id=(p.payload->>'parse_job_id')::uuid
                LEFT JOIN product.extractions e ON e.id=(p.payload->>'extraction_id')::uuid
                WHERE p.payload->>'status' NOT IN ('succeeded','needs_review','failed')
                AND (%s::uuid IS NULL OR p.id=%s)
                AND NOT product.extraction_disconnect_resolved((p.payload->>'extraction_id')::uuid)
                AND (p.payload->>'status'<>'submission_unknown'
                    OR d.state<>'active' OR d.expires_at<=clock_timestamp()
                    OR (p.payload->>'stage'='parse' AND j.payload->>'status'<>'submission_unknown')
                    OR (p.payload->>'stage'='extract' AND e.payload->>'status'<>'submission_unknown'))
                ORDER BY (p.payload->>'created_at')::timestamptz,p.id LIMIT %s""", (process_id, process_id, limit)).fetchall()
        changed = False
        for row in rows:
            try:
                changed |= self._advance_one(row)
            except ResourceNotFound:
                changed |= self._update(row, status="failed", stage="complete", issues=("source_unavailable",))
            except (QuotaError, ResourceLimitError, ExtractionProviderError) as exc:
                changed |= self._update(row, status="failed", stage="complete", issues=(exc.code,))
            except ExtractionConflict:
                # A currently full extraction queue is temporary. Existing
                # children continue to be driven by the operational worker.
                continue
        return changed

    def _advance_one(self, row):
        process = DocumentProcess.model_validate(row["payload"])
        owner = row["owner_key"]
        self.product.get_document(owner, process.document_id)
        if process.parse_result_id is None:
            if process.parse_job_id is None:
                settings = ParseSettings.model_validate(row["request"]["parse_settings"])
                job = self.product.enqueue_parse(owner, process.document_id, settings=settings,
                    idempotency_key="process-parse:" + str(process.id))
                return self._update(row, parse_job_id=job.id, status="parsing")
            job = self.product.get_job(owner, process.parse_job_id)
            if job.result_id is not None:
                return self._update(row, parse_result_id=job.result_id, status="queued", stage="extract", issues=())
            if job.status in {"failed", "cancelled"}:
                return self._update(row, status="failed", stage="complete", issues=("parse_failed",))
            return self._update(row, status="submission_unknown" if job.status == "submission_unknown" else "parsing")
        repository = ExtractionRepository(self.product)
        if process.extraction_id is None:
            parsed = self.product.get_parse_result(owner, process.parse_result_id)
            settings = ExtractionSettings.model_validate(row["request"]["extraction_settings"])
            run = enqueue_discovery(repository, owner, parsed, settings, "process-extract:" + str(process.id))
            return self._update(row, extraction_id=run.id, status="extracting", stage="extract", issues=())
        run = repository.get(owner, process.extraction_id)
        if run.status in TERMINAL:
            notes = ()
            with self.database.connect() as conn:
                actual = repository._row(conn, owner, run.id)
                link = output_link(conn, actual)
                if link:
                    notes = tuple(link["notes"])
            return self._update(row, status=run.status, stage="complete", template_id=run.template_id,
                template_version=run.template_version, issues=run.issues, notes=notes,
                raw_available=run.raw_artifact is not None)
        return self._update(row, status="submission_unknown" if run.status == "submission_unknown" else "extracting",
                            issues=run.issues, raw_available=run.raw_artifact is not None)
