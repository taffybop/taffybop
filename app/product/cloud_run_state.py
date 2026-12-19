"""Shared writer ownership and finite, at-least-once notification handling."""
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid5

from app.product.cloud_run_config import review_plan
from app.product.cloud_run_outbox import CloudRunOutbox, Notification, enqueue_continuation
from app.product.cloud_tasks import relay_once

_ROOT = Path(__file__).resolve().parents[2]
_CLOUD_SQL = _ROOT / "deployment/cloud-run/migrations"
_LOCAL_SQL = Path(__file__).with_name("migrations")
_TRIGGERS = {
    ("jobs", "cloud_run_parse_notification"),
    ("extractions", "cloud_run_extraction_notification"),
    ("document_processes", "cloud_run_process_notification"),
    ("cloud_run_outbox", "cloud_run_notification_guard"),
    ("cloud_run_outbox", "cloud_run_schedule_guard"),
    ("cloud_run_consumptions", "cloud_run_consumption_guard"),
    ("cloud_provider_windows", "cloud_provider_window_valid"),
    ("cloud_provider_windows", "cloud_provider_window_immutable"),
    ("operational_provider_reservations", "cloud_provider_reservation_limit"),
    ("cloud_domain_transitions", "cloud_domain_history_immutable"),
    ("cloud_domain_transitions", "cloud_domain_transition_valid"),
    ("cloud_domain_transitions", "cloud_domain_transition_applied"),
    ("cloud_run_deployment", "cloud_domain_pin_guard"),
}


class CloudStateError(RuntimeError):
    def __init__(self):
        super().__init__("Cloud deployment ownership or delivery state is unavailable")


def migration_files():
    paths = [p for folder in (_LOCAL_SQL, _CLOUD_SQL) for p in sorted(folder.glob("[0-9][0-9][0-9]_*.sql"))]
    if [p.name[:3] for p in paths] != [f"{i:03}" for i in range(1, 32)]:
        raise CloudStateError()
    return paths


def inventory(conn):
    return {r["version"]: r["sha256"] for r in conn.execute(
        "SELECT version, sha256 FROM product.schema_migrations")}


def verify_schema(conn):
    if inventory(conn) != {p.name: sha256(p.read_bytes()).hexdigest() for p in migration_files()}:
        raise CloudStateError()
    triggers = conn.execute("""SELECT c.relname,t.tgname FROM pg_trigger t
        JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='product' AND t.tgenabled IN ('O','A') AND NOT t.tgisinternal""")
    if not _TRIGGERS.issubset({(t["relname"], t["tgname"]) for t in triggers}):
        raise CloudStateError()


class Deployment:
    def __init__(self, database, config):
        self.database = database
        self.digest = review_plan(config)["config_sha256"]
        self.binding = config.external_controls

    def require_owner(self, conn):
        # The shared row lock prevents a normal handover while this request is
        # active. A dropped connection loses the lock and cannot pass this check.
        row = conn.execute("""SELECT d.active FROM product.cloud_run_deployment d
            JOIN product.deletion_ledger_binding b ON b.singleton AND b.ledger_id=d.ledger_id
            WHERE d.singleton AND d.active AND d.config_sha256=%s AND d.ledger_id=%s
            AND d.ready_manifest_sha256=%s FOR SHARE OF d,b""",
            (self.digest, self.binding.ledger_identity, self.binding.ready_manifest_sha256)).fetchone()
        if not row:
            raise CloudStateError()

    @contextmanager
    def guard(self, *, exclusive=False):
        with self.database.connect() as conn:
            conn.execute("SET LOCAL statement_timeout='5s'")
            conn.execute("SET LOCAL idle_in_transaction_session_timeout='175s'")
            self.require_owner(conn)
            if exclusive and not conn.execute(
                "SELECT pg_try_advisory_xact_lock(729041,142) AS held"
            ).fetchone()["held"]:
                raise CloudStateError()
            yield conn
            self.require_owner(conn)


def _latest(conn, event):
    return not conn.execute("""SELECT 1 FROM product.cloud_run_outbox
        WHERE entity_kind=%s AND entity_id=%s AND sequence_no>%s LIMIT 1""",
        (event["entity_kind"], event["entity_id"], event["sequence_no"])).fetchone()


def _record(conn, identity, outcome):
    conn.execute("INSERT INTO product.cloud_run_consumptions(event_id,outcome) VALUES(%s,%s)",
                 (identity, outcome))


class Delivery:
    """Commit consumption with its successor. Provider state has separate durable claims."""

    def __init__(self, deployment, publisher, *, executor=None, batch=3):
        if type(batch) is not int or not 1 <= batch <= 3:
            raise CloudStateError()
        self.deployment, self.publisher, self.executor, self.batch = deployment, publisher, executor, batch
        self.outbox = CloudRunOutbox(deployment.database, schedule_ahead_seconds=3600)

    def wake(self):
        # Called from the API's synchronous commit hook. Scheduled repair owns
        # delivery if this best-effort notification cannot be sent.
        try:
            relay_once(self.outbox, self.publisher, limit=1)
        except Exception:
            return

    async def process(self, identity: UUID):
        if not isinstance(identity, UUID) or self.executor is None:
            raise CloudStateError()
        with self.deployment.guard(exclusive=True) as conn:
            event = conn.execute("""SELECT o.*, c.event_id AS consumed
                FROM product.cloud_run_outbox o LEFT JOIN product.cloud_run_consumptions c ON c.event_id=o.id
                WHERE o.id=%s AND o.attempts>0 AND o.run_after<=clock_timestamp()""", (identity,)).fetchone()
            if not event:
                raise CloudStateError()
            if not event["consumed"]:
                outcome = "superseded"
                if _latest(conn, event):
                    target = Notification(identity, event["entity_kind"], event["entity_id"], event["depth"])
                    result = await self.executor.execute(target, assert_ownership=lambda: self.deployment.require_owner(conn))
                    self.deployment.require_owner(conn)
                    outcome = "handled"
                    if result.continuation_seconds is not None and _latest(conn, event):
                        enqueue_continuation(conn, identity, delay_seconds=result.continuation_seconds)
                        outcome = "continued"
                _record(conn, identity, outcome)
        # Never leave a network thread alive after the HTTP response. A failed
        # relay cannot roll back the receipt or cause a second provider call.
        await self._relay(1)

    async def repair(self):
        with self.deployment.guard(exclusive=True) as conn:
            # Wait past the queue's retry window, including the original
            # schedule and dispatch deadline. A fresh ID is essential after
            # Tasks has retained a completed or exhausted task name.
            lost = conn.execute("""SELECT o.* FROM product.cloud_run_outbox o
                WHERE o.delivery_state='task_accepted' AND o.depth<256 AND o.repairs<3
                AND greatest(o.accepted_at,o.run_after) < clock_timestamp()-interval '15 minutes'
                AND NOT EXISTS (SELECT 1 FROM product.cloud_run_consumptions c WHERE c.event_id=o.id)
                ORDER BY o.accepted_at,o.id LIMIT %s FOR UPDATE OF o SKIP LOCKED""", (self.batch,)).fetchall()
            for event in lost:
                if not _latest(conn, event):
                    _record(conn, event["id"], "superseded")
                    continue
                child = uuid5(event["id"], "taffybop-continuation/1")
                conn.execute("""INSERT INTO product.cloud_run_outbox
                    (id,entity_kind,entity_id,reason,parent_id,depth,repairs)
                    VALUES (%s,%s,%s,'continuation',%s,%s,%s)""",
                    (child, event["entity_kind"], event["entity_id"], event["id"],
                     event["depth"] + 1, event["repairs"] + 1))
                _record(conn, event["id"], "repaired")
        await self._relay(self.batch)

    async def _relay(self, limit):
        from app.product.cloud_tasks import relay_async
        with self.deployment.guard():
            await relay_async(self.outbox, self.publisher, limit=limit)
