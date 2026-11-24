"""Durable owner-scoped extraction/review lifecycle with conservative recovery."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import csv
import io
import json
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from app.product.contracts import Artifact, ParseResult
from app.product.extraction_allowance import ExtractionAllowanceError, reserve_extraction_attempt
from app.product.extraction_models import (
    ExtractionList, ExtractionRequest, ExtractionRun, ExtractionSettings, ReviewList,
    ReviewRequest, ReviewRevision,
)
from app.product.extraction_provider import MAX_RESPONSE_BYTES, build_messages
from app.product.extraction_validation import InvalidExtraction, validate_provider_output, validate_values
from app.product.discovery_repository import input_schema, output_schema, output_link, is_discovery, publish_template
from app.product.repository import IdempotencyConflict, ProductRepository, ResourceNotFound, _owner
from app.product.templates import TemplateRepository


class ExtractionConflict(ValueError):
    pass


class StaleExtractionClaim(ExtractionConflict):
    pass


def _ordered_values(schema, value):
    if schema["type"] == "object" and isinstance(value, dict):
        names = [name for name in schema["properties"] if name in value]
        return {**{name: _ordered_values(schema["properties"][name], value[name]) for name in names},
                **{name: item for name, item in value.items() if name not in schema["properties"]}}
    if schema["type"] == "array" and isinstance(value, list):
        return [_ordered_values(schema["items"], item) for item in value]
    return value


@dataclass(frozen=True)
class ExtractionClaim:
    run: ExtractionRun
    owner: str
    token: UUID


class ExtractionRepository:
    def __init__(self, product: ProductRepository, *, allowance=None, require_allowance=True, qualification=None):
        self.product = product
        self.database = product.database
        self.allowance = allowance
        self.require_allowance = require_allowance
        self.qualification=qualification
        if qualification is not None:
            from app.product.extraction_qualification import validated_authorization,ExtractionTransportError
            self.qualification=validated_authorization(qualification)
            if (allowance is None or allowance.id!=qualification.allowance_id or allowance.settings!=qualification.settings
                    or not require_allowance or not product.enforce_customer_quotas or not product.enforce_resource_limits
                    or product.deletion_ledger is None):raise ExtractionTransportError()

    @staticmethod
    def _payload(run):
        return Jsonb(run.model_dump(mode="json"))

    @staticmethod
    def _serialize(conn):
        # Shared outer order with parse lifecycle and retention. Reads stay
        # concurrent; v1 deliberately serializes short admission/publication
        # transactions around the single provider slot.
        conn.execute("SELECT pg_advisory_xact_lock(729041,103)")
        conn.execute("SELECT pg_advisory_xact_lock(729041,107)")

    def _row(self, conn, owner, identity, *, lock=False, require_source=True):
        row = conn.execute("SELECT * FROM product.extractions WHERE owner_key=%s AND id=%s"
                           + (" FOR UPDATE" if lock else ""), (owner, identity)).fetchone()
        if row is None:
            raise ResourceNotFound()
        if require_source:
            self.product._document(conn, owner, row["document_id"])
        return row

    @staticmethod
    def _public(conn, row):
        latest = conn.execute("SELECT coalesce(max(revision),0) AS revision FROM product.extraction_reviews WHERE extraction_id=%s",
                              (row["id"],)).fetchone()["revision"]
        payload = {**row["payload"], "review_revision": latest}
        from app.product.operational_disconnect_reconciliation import resolved_payload
        payload = resolved_payload(conn, payload, row["id"])
        link = output_link(conn, row)
        if link:
            payload.update(template_id=link["template_id"], template_version_id=link["template_version_id"],
                           template_version=link["version"])
        if isinstance(payload.get("values"), dict):
            schema = output_schema(conn, row)
            payload["values"] = _ordered_values(schema, payload["values"])
        return ExtractionRun.model_validate(payload)

    def enqueue(self, owner: str, request: ExtractionRequest, settings: ExtractionSettings,
                idempotency_key: str, *, simulation=False) -> ExtractionRun:
        owner = _owner(owner)
        request = ExtractionRequest.model_validate(request.model_dump())
        settings = ExtractionSettings.model_validate(settings.model_dump())
        from app.product.extraction_models import DISCOVERY_PROMPT_VERSIONS
        if settings.prompt_version in DISCOVERY_PROMPT_VERSIONS:
            raise InvalidExtraction("Use the automatic process entry point for discovery.")
        if request.model is not None and request.model != settings.model:
            raise InvalidExtraction("The selected model must match the server-pinned extraction settings.")
        if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 128 or any(
                not 32 <= ord(c) <= 126 for c in idempotency_key):
            raise ValueError("Invalid idempotency key")
        with self.database.connect() as conn:
            self._serialize(conn)
            # Owner lock makes duplicate admission and the per-owner queue bound atomic.
            conn.execute("SELECT 1 FROM product.owners WHERE owner_key=%s FOR UPDATE", (owner,))
            existing = conn.execute("SELECT * FROM product.extractions WHERE owner_key=%s AND idempotency_key=%s",
                                    (owner, idempotency_key)).fetchone()
            if existing:
                self.product._document(conn, owner, existing["document_id"])
                run = ExtractionRun.model_validate(existing["payload"])
                if (run.parse_result_id != request.parse_result_id or run.template_id != request.template_id
                        or run.template_version != request.template_version or run.settings != settings):
                    raise IdempotencyConflict("Idempotency key already has different extraction input")
                return self._public(conn, existing)
            source = conn.execute("SELECT * FROM product.parse_results WHERE owner_key=%s AND id=%s",
                                  (owner, request.parse_result_id)).fetchone()
            if source is None:
                raise ResourceNotFound()
            self.product._document(conn, owner, source["document_id"], lock=True)
            parsed = ParseResult.model_validate(source["payload"])
            template = TemplateRepository._template(conn, owner, request.template_id, lock=True)
            version = TemplateRepository._version(conn, owner, template["id"], request.template_version)
            schema = TemplateRepository.schema_for_version(conn, version["id"])
            build_messages(parsed, schema, settings)  # fail before admission; never truncate
            pending = conn.execute("""SELECT count(*) AS n FROM product.extractions WHERE owner_key=%s
                AND payload->>'status' IN ('queued','extracting','submission_unknown')
                AND NOT product.extraction_disconnect_resolved(id)""", (owner,)).fetchone()["n"]
            if pending >= 2:
                raise ExtractionConflict("At most two pending extractions are allowed per account.")
            simulated_source = conn.execute("SELECT 1 FROM product.test_allowance_reservations WHERE job_id=%s",
                                            (parsed.job_id,)).fetchone() is not None
            now = datetime.now(timezone.utc)
            run = ExtractionRun(id=uuid4(), document_id=parsed.document_id, parse_result_id=parsed.id,
                parse_sha256=parsed.raw.sha256, template_id=request.template_id, template_version=request.template_version,
                template_version_id=version["id"], status="queued", created_at=now, updated_at=now,
                model=settings.model, prompt_version=settings.prompt_version, settings=settings,
                evidence_kind="simulation" if simulation or simulated_source else "unverified")
            conn.execute("""INSERT INTO product.extractions
                (id,owner_key,document_id,parse_result_id,template_id,template_version_id,idempotency_key,payload)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (run.id, owner, run.document_id, run.parse_result_id, run.template_id, run.template_version_id,
                 idempotency_key, self._payload(run)))
            if self.product.enforce_customer_quotas:
                from app.product.quotas import reserve_extraction
                reserve_extraction(conn, owner, run)
            return run

    def get(self, owner, identity):
        with self.database.connect() as conn:
            return self._public(conn, self._row(conn, _owner(owner), identity))

    def list(self, owner, *, document_id=None, limit=25, cursor=None):
        owner = _owner(owner)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Invalid page size")
        before = None
        namespace = "extractions:" + str(document_id or "all")
        if cursor is not None:
            try:
                stamp, identity = TemplateRepository._decode_cursor(owner, namespace, cursor)
                stamp, identity = datetime.fromisoformat(stamp), UUID(identity)
                if stamp.tzinfo is None:
                    raise ValueError()
                before = stamp, identity
            except (ValueError, TypeError, OverflowError):
                raise ValueError("Invalid extraction cursor") from None
        with self.database.connect() as conn:
            if document_id is not None:
                self.product._document(conn, owner, document_id)
            visible, scanned, exhausted, last = [], 0, False, None
            batch_size = max(25, limit + 1)
            while len(visible) <= limit and scanned < 1000:
                rows = conn.execute("""SELECT e.* FROM product.extractions e JOIN product.documents d
                    ON (d.owner_key,d.id)=(e.owner_key,e.document_id) WHERE e.owner_key=%s AND d.state='active'
                    AND (d.expires_at IS NULL OR d.expires_at>clock_timestamp())
                    AND (e.purpose='template' OR EXISTS(SELECT 1 FROM product.discovery_outputs o WHERE o.extraction_id=e.id))"""
                    + (" AND e.document_id=%s" if document_id else "")
                    + (" AND ((e.payload->>'created_at')::timestamptz,e.id)<(%s,%s)" if before else "")
                    + " ORDER BY (e.payload->>'created_at')::timestamptz DESC,e.id DESC LIMIT %s",
                    (owner, *((document_id,) if document_id else ()), *(before or ()), batch_size)).fetchall()
                for row in rows:
                    scanned += 1
                    last = row
                    if self.product.deletion_ledger is None or self.product.deletion_ledger.get(row["document_id"]) is None:
                        visible.append(row)
                    if len(visible) > limit:
                        break
                if len(rows) < batch_size:
                    exhausted = True
                    break
                before = datetime.fromisoformat(last["payload"]["created_at"]), last["id"]
            items = tuple(self._public(conn, row) for row in visible[:limit])
        cursor_row = visible[limit - 1] if len(visible) > limit else last if not exhausted else None
        next_cursor = (TemplateRepository._encode_cursor(owner, namespace,
            [cursor_row["payload"]["created_at"], str(cursor_row["id"])]) if cursor_row else None)
        return ExtractionList(extractions=items, next_cursor=next_cursor)

    def claim(self, *, lease_seconds=120):
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 300:
            raise ValueError("Invalid lease")
        with self.database.connect() as conn:
            self._serialize(conn)
            if self.qualification is not None:
                from app.product.extraction_qualification import registered_transport
                registered_transport(conn,self.qualification,require_unexpired=True)
            stale = conn.execute("""SELECT * FROM product.extractions WHERE payload->>'status'='extracting'
                AND lease_until<=clock_timestamp() FOR UPDATE""").fetchall()
            for row in stale:
                self._change(conn, row, status="submission_unknown", issues=("worker_lease_expired",))
            if conn.execute("""SELECT 1 FROM product.extractions WHERE payload->>'status' IN ('extracting','submission_unknown')
                AND NOT product.extraction_disconnect_resolved(id) LIMIT 1""").fetchone():
                return None
            if self.require_allowance and self.allowance is None:
                return None
            row = conn.execute("""SELECT e.* FROM product.extractions e JOIN product.documents d
                ON (d.owner_key,d.id)=(e.owner_key,e.document_id) WHERE e.payload->>'status'='queued'
                AND d.state='active' AND (d.expires_at IS NULL OR d.expires_at>clock_timestamp())"""
                + (" AND e.id=ANY(%s)" if self.allowance else "") + """
                """ + (" AND e.owner_key=%s" if self.qualification else " AND NOT EXISTS(SELECT 1 FROM product.extraction_transport_authorizations t JOIN product.extraction_allowances a ON a.id=t.allowance_id WHERE a.payload->'run_ids' @> jsonb_build_array(e.id::text))") + """
                ORDER BY coalesce((SELECT max((past.payload->>'updated_at')::timestamptz)
                    FROM product.extractions past WHERE past.owner_key=e.owner_key
                    AND past.payload->>'status'<>'queued'),'-infinity'::timestamptz),
                    (e.payload->>'created_at')::timestamptz,e.id LIMIT 1 FOR UPDATE OF e""",
                ((list(self.allowance.run_ids),) if self.allowance else ()) + ((self.qualification.owner_key,) if self.qualification else ())).fetchone()
            if row is None:
                return None
            if self.allowance:
                parsed = ParseResult.model_validate(conn.execute("SELECT payload FROM product.parse_results WHERE id=%s",
                    (row["parse_result_id"],)).fetchone()["payload"])
                schema = input_schema(conn, row)
                run = ExtractionRun.model_validate(row["payload"])
                messages = build_messages(parsed, schema, run.settings)
                try:
                    reserve_extraction_attempt(conn, self.allowance, run, sum(len(message["content"]) for message in messages))
                except ExtractionAllowanceError:
                    return None
            token = uuid4()
            run = self._change(conn, row, status="extracting")
            conn.execute("UPDATE product.extractions SET claim_token=%s,lease_until=clock_timestamp()+(%s*interval '1 second') WHERE id=%s",
                         (token, lease_seconds, row["id"]))
            return ExtractionClaim(run, row["owner_key"], token)

    def _claim_row(self, conn, claim):
        self._serialize(conn)
        conn.execute("SELECT 1 FROM product.owners WHERE owner_key=%s FOR UPDATE", (claim.owner,))
        row = self._row(conn, claim.owner, claim.run.id, lock=True, require_source=False)
        binding=conn.execute("""SELECT t.id FROM product.extraction_allowance_reservations r
            JOIN product.extraction_transport_authorizations t ON t.allowance_id=r.allowance_id WHERE r.run_id=%s""",(claim.run.id,)).fetchone()
        if (binding is not None and (self.qualification is None or binding["id"]!=self.qualification.id)
                or self.qualification is not None and binding is None):
            raise StaleExtractionClaim("The extraction belongs to a different transport authority.")
        now = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
        if (row["claim_token"] != claim.token or row["payload"]["status"] != "extracting"
                or row["lease_until"] is None or row["lease_until"] <= now):
            raise StaleExtractionClaim("The extraction claim is no longer active.")
        return row

    def _change(self, conn, row, **changes):
        run = ExtractionRun.model_validate({**row["payload"], "updated_at": datetime.now(timezone.utc), **changes})
        conn.execute("UPDATE product.extractions SET payload=%s,raw_artifact_id=%s WHERE id=%s",
                     (self._payload(run), run.raw_artifact.id if run.raw_artifact else None, run.id))
        return run

    def inputs(self, claim):
        with self.database.connect() as conn:
            row = self._claim_row(conn, claim)
            self.product._document(conn, claim.owner, row["document_id"])
            parsed = conn.execute("SELECT payload FROM product.parse_results WHERE id=%s", (row["parse_result_id"],)).fetchone()
            schema = input_schema(conn, row)
            return ParseResult.model_validate(parsed["payload"]), schema

    def unknown(self, claim, code="extraction_submission_unknown", *, raw=None, diagnostic_code=None):
        from app.product.extraction_provider import TRANSPORT_DIAGNOSTIC_CODES
        issues = ((code, diagnostic_code) if type(diagnostic_code) is str
                  and diagnostic_code in TRANSPORT_DIAGNOSTIC_CODES else (code,))
        with self.database.connect() as conn:
            row = self._claim_row(conn, claim)
            artifact = None
            if raw:
                try:
                    self.product._document(conn, claim.owner, row["document_id"], lock=True)
                except ResourceNotFound:
                    pass
                else:
                    artifact = self._capture(conn, claim.owner, row["document_id"], raw)
                    self._claim_row(conn, claim)
            return self._change(conn, row, status="submission_unknown", issues=issues, raw_artifact=artifact)

    def fail(self, claim, code):
        with self.database.connect() as conn:
            row = self._claim_row(conn, claim)
            return self._change(conn, row, status="failed", issues=(code,))

    def complete(self, claim, observation):
        with self.database.connect() as conn:
            if claim.run.purpose == "discovery":
                self._serialize(conn)
                conn.execute("SELECT 1 FROM product.owners WHERE owner_key=%s FOR UPDATE", (claim.owner,))
            row = self._claim_row(conn, claim)
            try:
                self.product._document(conn, claim.owner, row["document_id"], lock=True)
            except ResourceNotFound:
                return self._change(conn, row, status="failed", issues=("source_unavailable",), usage=observation.usage)
            artifact = self._capture(conn, claim.owner, row["document_id"], observation.raw) if observation.raw else None
            values, fields, issues = None, (), ()
            status = "failed"
            if observation.error or not observation.raw:
                issues = (observation.error or "extraction_invalid_response",)
            else:
                parsed = ParseResult.model_validate(conn.execute("SELECT payload FROM product.parse_results WHERE id=%s",
                    (row["parse_result_id"],)).fetchone()["payload"])
                try:
                    if is_discovery(row):
                        from app.product.discovery import validate_output
                        from app.product.retention import ResourceLimitError
                        template, values, fields, issues = validate_output(observation.output, parsed)
                        try:
                            # A savepoint lets a quota/publication refusal retain
                            # the exact raw response and usage without another call.
                            with conn.transaction():
                                publish_template(conn, self.product, row, template, observation.output)
                        except ResourceLimitError as exc:
                            values, fields, issues = None, (), (exc.code,)
                        else:
                            status = "needs_review"
                    else:
                        schema = input_schema(conn, row)
                        values, fields, issues = validate_provider_output(schema, observation.output, parsed)
                        status = "needs_review" if issues else "succeeded"
                except InvalidExtraction:
                    issues = ("extraction_invalid_output",)
            self._claim_row(conn, claim)  # storage/validation cannot outlive the lease
            return self._change(conn, row, status=status, values=values, fields=fields, issues=issues,
                                raw_artifact=artifact, usage=observation.usage, provider_model=observation.provider_model)

    def _capture(self, conn, owner, document_id, raw):
        if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_RESPONSE_BYTES:
            raise ValueError("The extraction response exceeds the supported size.")
        artifact = Artifact(id=uuid4(), sha256=sha256(raw).hexdigest(), size_bytes=len(raw), media_type="application/json")
        self.product._write_artifact(conn, owner, document_id, artifact, raw)
        return artifact

    def review(self, owner, identity, request: ReviewRequest):
        owner = _owner(owner)
        request = ReviewRequest.model_validate(request.model_dump())
        with self.database.connect() as conn:
            self._serialize(conn)
            conn.execute("SELECT 1 FROM product.owners WHERE owner_key=%s FOR UPDATE", (owner,))
            row = self._row(conn, owner, identity, lock=True)
            run = self._public(conn, row)
            if run.status not in {"succeeded", "needs_review"}:
                raise ExtractionConflict("Only completed extraction values can be reviewed.")
            if run.review_revision != request.expected_revision:
                raise ExtractionConflict("The review changed. Reload before saving.")
            schema = output_schema(conn, row)
            normalized, _, issues = validate_values(schema, request.values)
            if any("value_type_invalid" in item or "unexpected_fields" in item or "row_limit" in item for item in issues):
                raise InvalidExtraction("Review values must match the template's field types.")
            if request.approved and issues:
                raise InvalidExtraction("Resolve required missing values before approving the review.")
            revision = ReviewRevision(id=uuid4(), extraction_id=identity, revision=run.review_revision + 1,
                values=normalized, approved=request.approved, created_at=datetime.now(timezone.utc))
            conn.execute("INSERT INTO product.extraction_reviews(id,owner_key,extraction_id,revision,payload) VALUES (%s,%s,%s,%s,%s)",
                (revision.id, owner, identity, revision.revision, Jsonb(revision.model_dump(mode="json"))))
            return revision

    def reviews(self, owner, identity):
        with self.database.connect() as conn:
            run = self._row(conn, _owner(owner), identity)
            schema = output_schema(conn, run)
            rows = conn.execute("SELECT payload FROM product.extraction_reviews WHERE owner_key=%s AND extraction_id=%s ORDER BY revision DESC LIMIT 100",
                                (owner, identity)).fetchall()
            return ReviewList(reviews=tuple(ReviewRevision.model_validate({**row["payload"],
                "values": _ordered_values(schema, row["payload"]["values"])}) for row in rows))

    def export(self, owner, identity, *, revision="original", format="json"):
        if format not in {"json", "csv"}:
            raise ValueError("Unsupported export format")
        owner = _owner(owner)
        with self.database.connect() as conn:
            row = self._row(conn, owner, identity)
            run = self._public(conn, row)
            if run.status not in {"succeeded", "needs_review"}:
                raise ExtractionConflict("The extraction does not have exportable values.")
            values, reviewed = run.values, None
            if revision != "original":
                try:
                    number = int(revision)
                    if str(number) != revision or number < 1:
                        raise ValueError()
                except (ValueError, TypeError):
                    raise ValueError("Invalid review revision") from None
                stored = conn.execute("SELECT payload FROM product.extraction_reviews WHERE owner_key=%s AND extraction_id=%s AND revision=%s",
                                      (owner, identity, number)).fetchone()
                if stored is None:
                    raise ResourceNotFound()
                schema = output_schema(conn, row)
                reviewed = ReviewRevision.model_validate({**stored["payload"],
                    "values": _ordered_values(schema, stored["payload"]["values"])})
                values = reviewed.values
            exported = {"schema_version": "2.0", "extraction_id": str(run.id), "revision": revision,
                "evidence_kind": run.evidence_kind, "document_id": str(run.document_id),
                "parse_result_id": str(run.parse_result_id), "parse_sha256": run.parse_sha256,
                "template_id": str(run.template_id), "template_version": run.template_version,
                "values": values, "original_fields": [field.model_dump(mode="json") for field in run.fields],
                "review": reviewed.model_dump(mode="json") if reviewed else None}
            if format == "json":
                return (json.dumps(exported, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode(), "application/json"
            buffer = io.StringIO(newline="")
            writer = csv.writer(buffer)
            writer.writerow(["extraction_id", "revision", "evidence_kind", "path", "value", "status", "review_approved", "original_evidence"])
            status_by_path = {field.path: field.status for field in run.fields}
            evidence_by_path = {field.path: [reference.model_dump(mode="json") for reference in field.evidence] for field in run.fields}
            def safe(value):
                text = str(value)
                return "'" + text if text[:1] in {"\t", "\r", "\n"} or text.lstrip().startswith(("=", "+", "-", "@")) else text
            def emit(value, path=""):
                if isinstance(value, dict):
                    for name, item in value.items(): emit(item, path + "/" + name)
                elif isinstance(value, list):
                    if not value: writer.writerow([str(run.id), revision, run.evidence_kind, path, "[]", "reviewed" if reviewed else "found",
                                                  reviewed.approved if reviewed else "", "[]"])
                    for index, item in enumerate(value): emit(item, path + "/" + str(index))
                else:
                    rendered = "null" if value is None else json.dumps(value) if not isinstance(value, str) else value
                    writer.writerow([str(run.id), revision, run.evidence_kind, path, safe(rendered) if isinstance(value, str) else rendered,
                                     "reviewed" if reviewed else status_by_path.get(path, "missing"),
                                     reviewed.approved if reviewed else "", json.dumps(evidence_by_path.get(path, []), ensure_ascii=False)])
            emit(values)
            return buffer.getvalue().encode(), "text/csv"
