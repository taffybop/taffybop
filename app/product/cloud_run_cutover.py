"""Explicit, offline-operator cutover functions. Never imported by either launcher.

A reviewed stop record is an external precondition. No database check can
establish that a separate Mac process will stay stopped or that IAM is correct.
"""
from hashlib import sha256

from app.product.cloud_run_state import CloudStateError, Deployment, inventory, migration_files, verify_schema
from app.product.cloud_run_import import verify_stopped_inventory
from app.product.control_storage import ControlStorageError, RemoteDeletionLedger


def _drained(conn):
    pending = conn.execute("""SELECT
        EXISTS (SELECT 1 FROM product.jobs WHERE payload->>'status' NOT IN ('succeeded','failed','cancelled'))
        OR EXISTS (SELECT 1 FROM product.extractions WHERE payload->>'status' NOT IN
            ('succeeded','needs_review','failed') AND NOT product.extraction_disconnect_resolved(id))
        OR EXISTS (SELECT 1 FROM product.document_processes WHERE payload->>'status' NOT IN
            ('succeeded','needs_review','failed')
            AND NOT product.extraction_disconnect_resolved((payload->>'extraction_id')::uuid))
        OR EXISTS (SELECT 1 FROM product.worker_executions WHERE capacity_slot IS NOT NULL)
        OR EXISTS (SELECT 1 FROM product.operational_provider_reservations r
            LEFT JOIN product.operational_provider_outcomes o ON o.operation_id=r.operation_id
            WHERE o.operation_id IS NULL)
        AS pending""").fetchone()
    if pending["pending"]:
        raise CloudStateError()


def install_stopped_deployment(database, config, ledger, *, reviewed_config_sha256, source_handover_sha256):
    """Install the cloud migrations and initial pin atomically on a drained 027 DB.

    Use only after an independent stopped-source review, publish_verified_import
    and destination qualification. Never replace a prior installation or grant
    provider authority. Both services require this exact pin for all work.
    """
    deployment = Deployment(database, config)
    c = deployment.binding
    if (not isinstance(ledger, RemoteDeletionLedger)
            or reviewed_config_sha256 != deployment.digest
            or c.ledger_identity != ledger.identity
            or c.ready_manifest_sha256 != ledger.ready_manifest_sha256
            or ledger.store.namespace != dict(bucket=c.bucket, prefix=c.prefix, endpoint_url=c.endpoint_url)):
        raise CloudStateError()
    try:
        verify_stopped_inventory(ledger, source_handover_sha256=source_handover_sha256)
    except ControlStorageError:
        raise CloudStateError() from None
    paths = migration_files()
    with database.connect() as conn:
        conn.execute("SET LOCAL lock_timeout='5s'")
        conn.execute("SELECT pg_advisory_xact_lock(729041,102)")
        if inventory(conn) != {p.name: sha256(p.read_bytes()).hexdigest() for p in paths[:27]}:
            raise CloudStateError()
        row = conn.execute("SELECT ledger_id FROM product.deletion_ledger_binding WHERE singleton FOR SHARE").fetchone()
        if not row or row["ledger_id"] != c.ledger_identity:
            raise CloudStateError()
        conn.execute("""LOCK TABLE product.jobs,product.extractions,product.document_processes,
            product.worker_executions,product.operational_provider_reservations,
            product.operational_provider_outcomes IN SHARE ROW EXCLUSIVE MODE""")
        _drained(conn)
        for path in paths[27:]:
            data = path.read_bytes()
            conn.execute(data.decode(), prepare=False)
            conn.execute("INSERT INTO product.schema_migrations(version,sha256) VALUES (%s,%s)",
                         (path.name, sha256(data).hexdigest()))
        verify_schema(conn)
        conn.execute("""INSERT INTO product.cloud_run_deployment(config_sha256,ledger_id,ready_manifest_sha256,active)
            VALUES(%s,%s,%s,true)""", (deployment.digest, c.ledger_identity, c.ready_manifest_sha256))
        deployment.require_owner(conn)
    return deployment.digest
