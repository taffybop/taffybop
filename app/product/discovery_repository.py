"""Discovery-specific bindings; input contracts and generated output stay distinct."""
from datetime import datetime, timezone
from uuid import uuid4

from psycopg.types.json import Jsonb

from app.product.discovery import response_schema
from app.product.extraction_models import DISCOVERY_PROMPT_VERSIONS
from app.product.templates import TemplateRepository
from app.product.repository import ResourceNotFound


def is_discovery(row):
    return row.get("purpose", "template") == "discovery"


def input_schema(conn, row):
    if is_discovery(row):
        return response_schema()
    return TemplateRepository.schema_for_version(conn, row["template_version_id"])


def output_link(conn, row):
    if not is_discovery(row):
        return None
    return conn.execute("""SELECT o.*,v.version FROM product.discovery_outputs o
        JOIN product.template_versions v ON (v.owner_key,v.id)=(o.owner_key,o.template_version_id)
        WHERE o.extraction_id=%s AND o.owner_key=%s AND o.document_id=%s""",
        (row["id"], row["owner_key"], row["document_id"])).fetchone()


def output_schema(conn, row):
    if not is_discovery(row):
        return input_schema(conn, row)
    link = output_link(conn, row)
    if link is None:
        raise ResourceNotFound()
    return TemplateRepository.schema_for_version(conn, link["template_version_id"])


def publish_template(conn, product, row, template, output):
    if product.enforce_resource_limits:
        from app.product.retention import admit_template
        admit_template(conn, row["owner_key"])
    identity, version_id, now = uuid4(), uuid4(), datetime.now(timezone.utc)
    conn.execute("""INSERT INTO product.templates(id,owner_key,current_version,created_at,updated_at)
        VALUES(%s,%s,1,%s,%s)""", (identity, row["owner_key"], now, now))
    TemplateRepository._insert_version(conn, row["owner_key"], identity, version_id, 1, template, now)
    conn.execute("""INSERT INTO product.discovery_outputs
        (extraction_id,owner_key,document_id,template_id,template_version_id,notes,complete)
        VALUES(%s,%s,%s,%s,%s,%s,%s)""", (row["id"], row["owner_key"], row["document_id"],
        identity, version_id, Jsonb(output["notes"]), output["complete"]))


def enqueue_discovery(repository, owner, parsed, settings, key):
    from app.product.extraction_models import ExtractionRun
    from app.product.extraction_provider import build_messages
    from app.product.extraction_repository import ExtractionConflict
    from app.product.repository import IdempotencyConflict, _owner
    from app.product.retention import admit_template
    owner = _owner(owner)
    if settings.prompt_version not in DISCOVERY_PROMPT_VERSIONS or settings.provider != "sarvam":
        raise ValueError("Discovery requires its explicitly versioned Sarvam protocol")
    build_messages(parsed, response_schema(), settings)
    with repository.database.connect() as conn:
        repository._serialize(conn)
        conn.execute("SELECT 1 FROM product.owners WHERE owner_key=%s FOR UPDATE", (owner,))
        repository.product._document(conn, owner, parsed.document_id, lock=True)
        source = conn.execute("SELECT payload FROM product.parse_results WHERE owner_key=%s AND id=%s",
                              (owner, parsed.id)).fetchone()
        if source is None or source["payload"]["raw"]["sha256"] != parsed.raw.sha256:
            raise ResourceNotFound()
        existing = conn.execute("SELECT * FROM product.extractions WHERE owner_key=%s AND idempotency_key=%s",
                                (owner, key)).fetchone()
        if existing:
            run = ExtractionRun.model_validate(existing["payload"])
            if (run.parse_result_id != parsed.id or run.settings != settings or not is_discovery(existing)):
                raise IdempotencyConflict("Discovery input changed")
            return repository._public(conn, existing)
        if repository.product.enforce_resource_limits:
            admit_template(conn, owner)
        pending = conn.execute("""SELECT count(*) AS n FROM product.extractions WHERE owner_key=%s
            AND payload->>'status' IN ('queued','extracting','submission_unknown')
            AND NOT product.extraction_disconnect_resolved(id)""", (owner,)).fetchone()["n"]
        if pending >= 2:
            raise ExtractionConflict("At most two pending extractions are allowed per account.")
        simulated = conn.execute("SELECT 1 FROM product.test_allowance_reservations WHERE job_id=%s",
                                 (parsed.job_id,)).fetchone() is not None
        now = datetime.now(timezone.utc)
        run = ExtractionRun(id=uuid4(), document_id=parsed.document_id, parse_result_id=parsed.id,
            parse_sha256=parsed.raw.sha256, template_id=None, template_version_id=None, template_version=None,
            purpose="discovery", status="queued", created_at=now, updated_at=now,
            model=settings.model, prompt_version=settings.prompt_version, settings=settings,
            evidence_kind="simulation" if simulated else "unverified")
        conn.execute("""INSERT INTO product.extractions
            (id,owner_key,document_id,parse_result_id,template_id,template_version_id,idempotency_key,payload,purpose)
            VALUES(%s,%s,%s,%s,NULL,NULL,%s,%s,'discovery')""",
            (run.id, owner, run.document_id, run.parse_result_id, key, repository._payload(run)))
        if repository.product.enforce_customer_quotas:
            from app.product.quotas import reserve_extraction
            reserve_extraction(conn, owner, run)
        return run
