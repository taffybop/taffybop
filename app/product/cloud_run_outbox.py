"""Transactional, bounded Cloud Tasks notification foundation; no HTTP transport.

Jobs/extractions/processes remain the source of truth. A task contains only an
opaque notification UUID, and ``task_accepted`` means the task service accepted
the notification, NEVER that the worker finished or a provider request succeeded.
Provider admission, ownership, fences and unknown-submission handling must still
run inside the authenticated worker endpoint.

Candidate migration is deliberately staged at
``deployment/cloud-run/migrations/028_cloud_run_outbox.sql``. It is not in the
local launcher's frozen migration inventory. Nothing here migrates or seeds
existing work automatically. A cutover must explicitly review pending work.

After a relay crash following task acceptance, reclaim the same row and use the
same deterministic task ID. A future transport can treat confirmed AlreadyExists
for that exact task name as acceptance; ambiguous outcomes use bounded retries.
Exhausted events remain for operator review, not automatic replacement. This is
at-least-once notification, not exactly-once external execution.
"""
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
from uuid import UUID, uuid4, uuid5

from app.product.database import Database


MAX_ATTEMPTS = 8
MAX_CONTINUATION_DEPTH = 256
ENTITY_KINDS = frozenset({"parse", "extraction", "process"})
ERROR_CODES = frozenset({"retryable", "transport_unknown", "rejected"})


class OutboxError(ValueError):
    """Only fixed, content-free diagnostics are raised by this module."""


class OutboxClaimLost(OutboxError):
    pass


def _uuid(value):
    if not isinstance(value, UUID):
        raise OutboxError("An opaque UUID is required")
    return value


def _bound(value, lower, upper):
    if type(value) is not int or not lower <= value <= upper:
        raise OutboxError("Notification bound is invalid")
    return value


def _transactional(connection):
    if connection.autocommit:
        raise OutboxError("Notification enqueue requires a caller-owned transaction")


def task_id(event_id: UUID) -> str:
    """Stable task-ID component; the cloud adapter supplies its pinned queue path."""
    return "taffybop-" + sha256(_uuid(event_id).bytes).hexdigest()


def task_body(event_id: UUID) -> bytes:
    """No document/workspace/provider information crosses the task boundary."""
    return json.dumps({"event_id": str(_uuid(event_id))}, separators=(",", ":")).encode()


@dataclass(frozen=True)
class Notification:
    id: UUID
    entity_kind: str
    entity_id: UUID
    depth: int

    @property
    def event_id(self) -> UUID:
        return self.id


@dataclass(frozen=True)
class NotificationClaim(Notification):
    claim_token: UUID
    attempt: int
    lease_until: datetime
    available_at: datetime


def enqueue(connection, entity_kind: str, entity_id: UUID, *, event_id: UUID,
            delay_seconds: int = 0) -> UUID:
    """Explicit reviewed notification in the caller's transaction; no commit.

    Reusing an event ID is idempotent only for the same entity. Retry never
    alters the original scheduling time or reopens a terminal delivery.
    """
    if entity_kind not in ENTITY_KINDS:
        raise OutboxError("Unsupported notification entity")
    _transactional(connection)
    _uuid(entity_id); _uuid(event_id); _bound(delay_seconds, 0, 3600)
    connection.execute("""INSERT INTO product.cloud_run_outbox
        (id,entity_kind,entity_id,reason,available_at)
        VALUES(%s,%s,%s,'explicit',clock_timestamp()+make_interval(secs=>%s))
        ON CONFLICT(id) DO NOTHING""", (event_id, entity_kind, entity_id, delay_seconds))
    row = connection.execute("SELECT entity_kind,entity_id,reason FROM product.cloud_run_outbox WHERE id=%s",
                             (event_id,)).fetchone()
    if not row or (row["entity_kind"], row["entity_id"], row["reason"]) != (entity_kind, entity_id, "explicit"):
        raise OutboxError("Notification ID is already bound to different work")
    return event_id


def enqueue_continuation(connection, parent_event_id: UUID, *, delay_seconds: int = 1,
                         max_depth: int = MAX_CONTINUATION_DEPTH) -> UUID:
    """At most one deterministic child per event, atomically with finite work.

    It is legal before the relay's acceptance ACK: Cloud Tasks may deliver while
    its create response is still in flight. This function does not signal work
    completion, bypass provider gates, or create an unbounded continuation loop.
    """
    _uuid(parent_event_id); _bound(delay_seconds, 1, 3600)
    _bound(max_depth, 1, MAX_CONTINUATION_DEPTH)
    _transactional(connection)
    parent = connection.execute("SELECT * FROM product.cloud_run_outbox WHERE id=%s FOR UPDATE",
                                (parent_event_id,)).fetchone()
    if not parent:
        raise OutboxError("Continuation parent does not exist")
    if parent["depth"] >= max_depth:
        raise OutboxError("Continuation limit reached; review durable work")
    event_id = uuid5(parent_event_id, "taffybop-continuation/1")
    connection.execute("""INSERT INTO product.cloud_run_outbox
        (id,entity_kind,entity_id,reason,parent_id,depth,available_at)
        VALUES(%s,%s,%s,'continuation',%s,%s,clock_timestamp()+make_interval(secs=>%s))
        ON CONFLICT(parent_id) DO NOTHING""", (event_id, parent["entity_kind"], parent["entity_id"],
                                              parent_event_id, parent["depth"] + 1, delay_seconds))
    child = connection.execute("SELECT id FROM product.cloud_run_outbox WHERE parent_id=%s",
                               (parent_event_id,)).fetchone()
    if not child or child["id"] != event_id:
        raise OutboxError("Continuation identity does not match")
    return event_id


class CloudRunOutbox:
    def __init__(self, database: Database, *, schedule_ahead_seconds: int = 0):
        self.database = database
        self.schedule_ahead_seconds = _bound(schedule_ahead_seconds, 0, 3600)

    def get(self, event_id: UUID) -> Notification:
        """Resolve an authenticated task's opaque ID without trusting task metadata."""
        _uuid(event_id)
        with self.database.connect() as connection:
            connection.execute("SET TRANSACTION READ ONLY")
            connection.execute("SET LOCAL statement_timeout='5s'")
            row = connection.execute("SELECT id,entity_kind,entity_id,depth FROM product.cloud_run_outbox WHERE id=%s",
                                     (event_id,)).fetchone()
        if not row:
            raise OutboxError("Notification does not exist")
        return Notification(**row)

    def claim(self, *, limit: int = 1, lease_seconds: int = 60) -> tuple[NotificationClaim, ...]:
        """Bounded relay claim, never a worker/provider execution claim."""
        _bound(limit, 1, 100); _bound(lease_seconds, 10, 300)
        with self.database.connect() as connection:
            connection.execute("SET LOCAL statement_timeout='5s'")
            # A crash on the final allowed attempt is retained as exhausted.
            connection.execute("""WITH expired AS (
                SELECT id FROM product.cloud_run_outbox
                WHERE delivery_state='leased' AND lease_until<=clock_timestamp() AND attempts=%s
                ORDER BY lease_until,id LIMIT %s FOR UPDATE SKIP LOCKED
            ) UPDATE product.cloud_run_outbox o SET delivery_state='exhausted',
                claim_token=NULL,lease_until=NULL,last_error=COALESCE(last_error,'lease_expired')
                FROM expired WHERE o.id=expired.id""", (MAX_ATTEMPTS, limit))
            rows = connection.execute("""SELECT id,entity_kind,entity_id,depth,available_at FROM product.cloud_run_outbox
                WHERE attempts<%s AND ((delivery_state='pending' AND
                        (available_at<=clock_timestamp() OR
                        (reason='continuation' AND attempts=0 AND
                         available_at<=clock_timestamp()+make_interval(secs=>%s))))
                    OR (delivery_state='leased' AND lease_until<=clock_timestamp()))
                ORDER BY available_at,created_at,id LIMIT %s FOR UPDATE SKIP LOCKED""",
                                      (MAX_ATTEMPTS, self.schedule_ahead_seconds, limit)).fetchall()
            claims = []
            for row in rows:
                token = uuid4()
                leased = connection.execute("""UPDATE product.cloud_run_outbox SET delivery_state='leased',
                    attempts=attempts+1,claim_token=%s,lease_until=clock_timestamp()+make_interval(secs=>%s)
                    WHERE id=%s RETURNING attempts,lease_until""", (token, lease_seconds, row["id"])).fetchone()
                claims.append(NotificationClaim(**row, claim_token=token,
                                                attempt=leased["attempts"], lease_until=leased["lease_until"]))
        return tuple(claims)

    def acknowledge(self, event_id: UUID, claim_token: UUID) -> None:
        """Record confirmed task-service acceptance; do not alter durable work."""
        _uuid(event_id); _uuid(claim_token)
        with self.database.connect() as connection:
            connection.execute("SET LOCAL statement_timeout='5s'")
            changed = connection.execute("""UPDATE product.cloud_run_outbox SET delivery_state='task_accepted',
                accepted_at=clock_timestamp(),claim_token=NULL,lease_until=NULL
                WHERE id=%s AND delivery_state='leased' AND claim_token=%s AND lease_until>clock_timestamp()""",
                                         (event_id, claim_token)).rowcount
            if changed != 1:
                raise OutboxClaimLost("Notification lease is no longer current")

    def retry(self, event_id: UUID, claim_token: UUID, *, delay_seconds: int,
              error_code: str) -> None:
        """Retain only a bounded category, never a transport exception or body."""
        _uuid(event_id); _uuid(claim_token); _bound(delay_seconds, 1, 3600)
        if error_code not in ERROR_CODES:
            raise OutboxError("Unsupported notification failure category")
        with self.database.connect() as connection:
            connection.execute("SET LOCAL statement_timeout='5s'")
            changed = connection.execute("""UPDATE product.cloud_run_outbox
                SET delivery_state=CASE WHEN attempts=%s THEN 'exhausted' ELSE 'pending' END,
                    available_at=greatest(available_at,clock_timestamp()+make_interval(secs=>%s)),last_error=%s,
                    claim_token=NULL,lease_until=NULL
                WHERE id=%s AND delivery_state='leased' AND claim_token=%s AND lease_until>clock_timestamp()""",
                                         (MAX_ATTEMPTS, delay_seconds, error_code, event_id, claim_token)).rowcount
            if changed != 1:
                raise OutboxClaimLost("Notification lease is no longer current")
