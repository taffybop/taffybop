"""Explicit resource policies, external revocation ledger, and bounded cleanup.

Keep the deletion ledger outside ordinary database/artifact restores. Revocation
is fsynced there before a database tombstone; source reads consult both. Unknown
or active work keeps its bytes. Physical cleanup requires terminal state and
also scrubs document-derived database values while retaining billing/audit IDs.
"""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field, StringConstraints, field_validator
from psycopg.types.json import Jsonb

from app.product.contracts import Contract, Job
from app.product.database import Database
from app.product.quotas import settle_parse
from app.product.storage import ArtifactConflictError, ArtifactStorageError, LocalArtifactStore


class ResourceLimitError(ValueError):
    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(message)


class ResourcePolicy(Contract):
    policy_id: Annotated[str, StringConstraints(strict=True, pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
    version: Annotated[int, Field(strict=True, ge=1, le=2147483647)]
    max_storage_bytes: Annotated[int, Field(strict=True, ge=0, le=10**15)]
    max_templates: Annotated[int, Field(strict=True, ge=0, le=100000)]
    retention_days: Annotated[int, Field(strict=True, ge=1, le=3650)]


def register_resource_policy(database: Database, policy: ResourcePolicy):
    policy = ResourcePolicy.model_validate(policy.model_dump())
    payload = policy.model_dump(mode="json")
    with database.connect() as conn:
        conn.execute("INSERT INTO product.resource_policies(policy_id,version,payload) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                     (policy.policy_id,policy.version,Jsonb(payload)))
        row = conn.execute("SELECT payload FROM product.resource_policies WHERE policy_id=%s AND version=%s",
                           (policy.policy_id,policy.version)).fetchone()
        if row["payload"] != payload:
            raise ResourceLimitError("resource_policy_conflict", "This resource policy version has different limits.")


def assign_resource_policy(database: Database, owner: str, policy_id: str, version: int):
    from app.product.repository import _owner
    owner = _owner(owner)
    with database.connect() as conn:
        if not conn.execute("SELECT 1 FROM product.resource_policies WHERE policy_id=%s AND version=%s", (policy_id,version)).fetchone():
            raise ResourceLimitError("resource_policy_missing", "The resource policy does not exist.")
        conn.execute("INSERT INTO product.owners(owner_key) VALUES (%s) ON CONFLICT DO NOTHING", (owner,))
        conn.execute("SELECT 1 FROM product.owners WHERE owner_key=%s FOR UPDATE", (owner,))
        conn.execute("""INSERT INTO product.owner_resource_policies(owner_key,policy_id,policy_version) VALUES (%s,%s,%s)
            ON CONFLICT(owner_key) DO UPDATE SET policy_id=excluded.policy_id,policy_version=excluded.policy_version""", (owner,policy_id,version))


def _policy(conn, owner):
    conn.execute("SELECT 1 FROM product.owners WHERE owner_key=%s FOR UPDATE", (owner,))
    row = conn.execute("""SELECT p.payload FROM product.owner_resource_policies a JOIN product.resource_policies p
        ON (p.policy_id,p.version)=(a.policy_id,a.policy_version) WHERE a.owner_key=%s""", (owner,)).fetchone()
    if row is None:
        raise ResourceLimitError("resource_policy_required", "A resource allowance must be assigned first.")
    return ResourcePolicy.model_validate(row["payload"])


def _storage_bytes(conn, owner):
    return conn.execute("""SELECT coalesce(sum(a.size_bytes),0) AS value FROM product.artifacts a
        WHERE a.owner_key=%s AND NOT EXISTS(SELECT 1 FROM product.artifact_purges p WHERE p.artifact_id=a.id)""", (owner,)).fetchone()["value"]


def admit_storage(conn, owner, size_bytes) -> ResourcePolicy:
    policy = _policy(conn, owner)
    if _storage_bytes(conn, owner) + size_bytes > policy.max_storage_bytes:
        raise ResourceLimitError("storage_limit", "Your storage allowance cannot hold this file or result.")
    return policy


def admit_template(conn, owner):
    policy = _policy(conn, owner)
    count = conn.execute("SELECT count(*) AS n FROM product.templates WHERE owner_key=%s AND archived_at IS NULL", (owner,)).fetchone()["n"]
    if count >= policy.max_templates:
        raise ResourceLimitError("template_limit", "Your saved template allowance has been reached.")


def resource_usage(database: Database, owner: str) -> dict:
    from app.product.repository import _owner
    with database.connect() as conn:
        try:
            policy = _policy(conn, _owner(owner))
        except ResourceLimitError:
            policy = None
        used = int(_storage_bytes(conn, owner))
        count = conn.execute("SELECT count(*) AS n FROM product.templates WHERE owner_key=%s AND archived_at IS NULL", (owner,)).fetchone()["n"]
    return {"configured": policy is not None, "policy": policy.model_dump() if policy else None,
            "storage_bytes": used, "templates": count,
            "storage_available_bytes": max(0, policy.max_storage_bytes-used) if policy else 0}


class DeletionRecord(Contract):
    document_id: UUID
    owner_key: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=200)]
    reason: Literal["deleted", "expired"]
    revoked_at: AwareDatetime

    @field_validator("owner_key")
    @classmethod
    def printable_owner(cls, value):
        if not value.isprintable():
            raise ValueError("Invalid principal")
        return value


class LocalDeletionLedger:
    """Owner-private write-once records. Back up separately from content/DB."""
    def __init__(self, root: Path):
        self.store = LocalArtifactStore(root)
        self.root = self.store.root
        with self.store._directory() as directory:
            temporary=".ledger-id-"+str(uuid4())
            fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o400,dir_fd=directory)
            with os.fdopen(fd,"wb") as stream:
                stream.write(str(uuid4()).encode());stream.flush();os.fsync(stream.fileno())
            try:
                os.link(temporary,".ledger-id",src_dir_fd=directory,dst_dir_fd=directory,follow_symlinks=False)
            except FileExistsError:
                pass
            finally:
                os.unlink(temporary,dir_fd=directory)
                os.fsync(directory)
            fd=os.open(".ledger-id",os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
            with os.fdopen(fd,"rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ArtifactStorageError("invalid deletion ledger identity")
                self.identity=UUID(stream.read(64).decode())

    def require_ready(self):
        with self.store._directory() as directory:
            # A running process must not trust its cached identity after the
            # mounted directory has been removed or replaced during recovery.
            # Missing revocations on a different mount must fail closed.
            fd=os.open(".ledger-id",os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
            with os.fdopen(fd,"rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ArtifactStorageError("invalid deletion ledger identity")
                try:
                    identity=UUID(stream.read(64).decode())
                except (ValueError,UnicodeDecodeError) as exc:
                    raise ArtifactStorageError("invalid deletion ledger identity") from exc
            if identity!=self.identity:
                raise ArtifactStorageError("deletion ledger identity changed")
            try:
                os.stat(".importing",dir_fd=directory,follow_symlinks=False)
            except FileNotFoundError:
                return
        raise ArtifactStorageError("deletion ledger import is incomplete")

    def get(self, document_id: UUID, *, _allow_incomplete=False) -> DeletionRecord | None:
        if not isinstance(document_id,UUID):
            raise TypeError("document_id must be a UUID")
        if not _allow_incomplete:
            self.require_ready()
        with self.store._directory() as directory:
            try:
                fd = os.open(str(document_id), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            except FileNotFoundError:
                return None
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
                    raise ArtifactStorageError("invalid deletion ledger record")
                raw = stream.read(4097)
        record = DeletionRecord.model_validate_json(raw)
        if record.document_id != document_id:
            raise ArtifactStorageError("deletion ledger identity mismatch")
        return record

    def record(self, value: DeletionRecord, *, _allow_incomplete=False) -> DeletionRecord:
        value = DeletionRecord.model_validate(value.model_dump())
        existing = self.get(value.document_id,_allow_incomplete=_allow_incomplete)
        if existing:
            if existing.owner_key != value.owner_key:
                raise ArtifactStorageError("deletion ledger ownership mismatch")
            return existing
        try:
            self.store.put(value.document_id, (value.model_dump_json()+"\n").encode())
            return value
        except ArtifactConflictError:
            existing = self.get(value.document_id,_allow_incomplete=_allow_incomplete)
            if existing and existing.owner_key == value.owner_key:
                return existing
            raise

    def records(self, *, limit=1000):
        if type(limit) is not int or not 1 <= limit <= 100000:
            raise ValueError("Invalid ledger batch size")
        self.require_ready()
        with self.store._directory() as directory, os.scandir(directory) as entries:
            count = 0
            for entry in entries:
                try:
                    identity = UUID(entry.name)
                except ValueError:
                    continue
                if str(identity) != entry.name:
                    continue
                if count == limit:
                    raise ResourceLimitError("ledger_batch_limit", "Use a larger explicit ledger replay batch.")
                count += 1
                yield self.get(identity)

    def export_manifest(self, destination: Path, *, limit=100000):
        self.require_ready()
        records = [record.model_dump(mode="json") for record in self.records(limit=limit)]
        payload={"ledger_id":str(self.identity),"records":records}
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        data = json.dumps({"version": 1, "sha256": hashlib.sha256(body).hexdigest(), **payload}).encode()
        fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data); stream.flush(); os.fsync(stream.fileno())
        return len(records)

    def import_manifest(self, source: Path):
        with source.open("rb") as stream:
            raw = stream.read(32*1024*1024+1)
        if len(raw)>32*1024*1024:
            raise ValueError("Deletion manifest is too large")
        value = json.loads(raw)
        if (not isinstance(value, dict) or set(value)!={"version","sha256","ledger_id","records"}
                or type(value["version"]) is not int or value["version"]!=1):
            raise ValueError("Invalid deletion manifest")
        records = value["records"]
        if not isinstance(records,list) or len(records)>100000:
            raise ValueError("Invalid deletion manifest records")
        identity=UUID(value["ledger_id"])
        body = json.dumps({"ledger_id":value["ledger_id"],"records":records},sort_keys=True,separators=(",",":")).encode()
        if hashlib.sha256(body).hexdigest()!=value["sha256"]:
            raise ValueError("Deletion manifest integrity mismatch")
        validated = [DeletionRecord.model_validate(record) for record in records]
        if len({record.document_id for record in validated})!=len(validated):
            raise ValueError("Deletion manifest contains duplicate document IDs")
        for record in validated:
            existing=self.get(record.document_id,_allow_incomplete=True)
            if existing and existing.owner_key!=record.owner_key:
                raise ValueError("Deletion manifest ownership conflicts with this ledger")
        with self.store._directory() as directory:
            if identity!=self.identity:
                with os.scandir(directory) as entries:
                    if any(not entry.name.startswith(".") for entry in entries):
                        raise ValueError("Cannot replace a populated deletion ledger identity")
            # A failed or partial restore must prevent subsequent source reads
            # and application startup until the same import is completed.
            marker=value["sha256"].encode()
            try:
                fd=os.open(".importing",os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=directory)
            except FileExistsError:
                fd=os.open(".importing",os.O_RDONLY|os.O_NOFOLLOW,dir_fd=directory)
                with os.fdopen(fd,"rb") as stream:
                    if stream.read(65)!=marker:
                        raise ValueError("A different deletion import is incomplete")
            else:
                with os.fdopen(fd,"wb") as stream:
                    stream.write(marker);stream.flush();os.fsync(stream.fileno())
                os.fsync(directory)
            if identity!=self.identity:
                temporary=".ledger-id-"+str(uuid4())
                fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o400,dir_fd=directory)
                with os.fdopen(fd,"wb") as stream:
                    stream.write(str(identity).encode());stream.flush();os.fsync(stream.fileno())
                os.replace(temporary,".ledger-id",src_dir_fd=directory,dst_dir_fd=directory)
                os.fsync(directory)
                self.identity=identity
        for record in validated:
            self.record(record,_allow_incomplete=True)
        with self.store._directory() as directory:
            try:
                os.unlink(".importing",dir_fd=directory)
            except FileNotFoundError:
                pass  # Another identical fully-completed import consumed it.
            os.fsync(directory)
        return len(validated)


def bind_deletion_ledger(database,ledger):
    ledger.require_ready()
    with database.connect() as conn:
        if isinstance(ledger, LocalDeletionLedger):
            conn.execute("INSERT INTO product.deletion_ledger_binding(singleton,ledger_id) VALUES(true,%s) ON CONFLICT DO NOTHING",(ledger.identity,))
        else:
            conn.execute("SET TRANSACTION READ ONLY")
        row=conn.execute("SELECT ledger_id FROM product.deletion_ledger_binding WHERE singleton").fetchone()
        if not row or row["ledger_id"]!=ledger.identity:
            raise ArtifactStorageError("database requires its original independently restored deletion ledger")


def revoke_document(conn, ledger: LocalDeletionLedger, row, *, reason: str):
    # External fsync precedes the tombstone. A DB failure cannot undo revocation.
    now = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
    record = ledger.record(DeletionRecord(document_id=row["id"], owner_key=row["owner_key"], reason=reason, revoked_at=now))
    _reapply(conn, record)


def _reapply(conn, record):
    row = conn.execute("SELECT * FROM product.documents WHERE id=%s AND owner_key=%s FOR UPDATE",
                       (record.document_id,record.owner_key)).fetchone()
    if row is None:
        return False  # A snapshot before upload may not contain this document.
    conn.execute("""INSERT INTO product.document_revocations(document_id,owner_key,reason,revoked_at)
        VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING""", (record.document_id,record.owner_key,record.reason,record.revoked_at))
    # Use deleted for replay even when an old snapshot lacks the expiry deadline.
    conn.execute("UPDATE product.documents SET state='deleted',deleted_at=%s WHERE id=%s",
                 (max(record.revoked_at,row["created_at"]),record.document_id))
    return True


class RetentionManager:
    def __init__(self, repository):
        self.repository = repository
        self.database, self.storage, self.ledger = repository.database, repository.storage, repository.deletion_ledger
        if self.ledger is None:
            raise ValueError("An independent deletion ledger is required")

    def reapply_deletions(self, *, limit=100000):
        count = 0
        for record in self.ledger.records(limit=limit):
            with self.database.connect() as conn:
                count += int(_reapply(conn, record))
        return {"reapplied": count}

    def sweep(self, *, limit=100):
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Cleanup limit must be 1-1000")
        result = {"revoked": 0, "purged_documents": 0, "purged_artifacts": 0, "pending_documents": 0}
        with self.database.connect() as conn:
            rows = conn.execute("""SELECT d.* FROM product.documents d WHERE
                (d.state<>'active' OR d.expires_at<=clock_timestamp()) AND
                NOT EXISTS(SELECT 1 FROM product.document_content_purges p WHERE p.document_id=d.id)
                ORDER BY d.created_at,d.id LIMIT %s""", (limit,)).fetchall()
        for candidate in rows:
            with self.database.connect() as conn:
                # Parse worker and extraction admission serialize before source locks.
                conn.execute("SELECT pg_advisory_xact_lock(729041, 103)")
                conn.execute("SELECT pg_advisory_xact_lock(729041, 107)")
                row = conn.execute("SELECT * FROM product.documents WHERE id=%s FOR UPDATE", (candidate["id"],)).fetchone()
                revoke_document(conn,self.ledger,row,reason="expired" if row["state"]=="active" else "deleted")
                result["revoked"] += 1
                for job_row in conn.execute("SELECT payload FROM product.jobs WHERE document_id=%s AND payload->>'status'='queued' FOR UPDATE", (row["id"],)).fetchall():
                    job = Job.model_validate(job_row["payload"])
                    now = max(datetime.now(timezone.utc),job.updated_at)
                    cancelled = Job.model_validate({**job.model_dump(),"status":"cancelled","cancellation_confirmed":True,
                        "cancellation_requested_at":now,"finished_at":now,"updated_at":now})
                    conn.execute("UPDATE product.jobs SET payload=%s WHERE id=%s", (Jsonb(cancelled.model_dump(mode="json")),job.id))
                    settle_parse(conn,cancelled)
                conn.execute("""UPDATE product.extractions SET payload=payload || jsonb_build_object(
                    'status','failed','issues',jsonb_build_array('source_unavailable'),'updated_at',clock_timestamp())
                    WHERE document_id=%s AND payload->>'status'='queued'""", (row["id"],))
                if not conn.execute("SELECT product.retention_terminal(%s) AS ready", (row["id"],)).fetchone()["ready"]:
                    result["pending_documents"] += 1
                    continue
                conn.execute("SELECT pg_advisory_xact_lock(729041, 110)")
                artifacts = conn.execute("SELECT id FROM product.artifacts WHERE document_id=%s", (row["id"],)).fetchall()
                for artifact in artifacts:
                    self.storage.delete(artifact["id"])
                    conn.execute("INSERT INTO product.artifact_purges(artifact_id) VALUES (%s) ON CONFLICT DO NOTHING", (artifact["id"],))
                    result["purged_artifacts"] += 1
                conn.execute("INSERT INTO product.document_content_purges(document_id) VALUES (%s) ON CONFLICT DO NOTHING", (row["id"],))
                conn.execute("UPDATE product.parse_results SET payload=product.scrub_parse(payload) WHERE document_id=%s", (row["id"],))
                conn.execute("UPDATE product.extractions SET payload=product.scrub_extraction(payload) WHERE document_id=%s", (row["id"],))
                conn.execute("""UPDATE product.extraction_reviews SET payload=payload || '{"values":{}}'::jsonb
                    WHERE extraction_id IN(SELECT id FROM product.extractions WHERE document_id=%s)""", (row["id"],))
                conn.execute("UPDATE product.discovery_outputs SET notes='[]'::jsonb WHERE document_id=%s", (row["id"],))
                conn.execute("""UPDATE product.document_processes SET payload=payload || '{"notes":[],"raw_available":false}'::jsonb
                    WHERE document_id=%s""", (row["id"],))
                conn.execute("UPDATE product.documents SET display_name='deleted-document' WHERE id=%s", (row["id"],))
                result["purged_documents"] += 1
        return result

    @staticmethod
    def _validate_orphan_bounds(min_age_seconds, limit):
        if type(min_age_seconds) is not int or not 60 <= min_age_seconds <= 365*86400 or type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Explicit bounded orphan collection requires an age of at least 60 seconds")

    def collect_orphans(self, *, min_age_seconds=3600, limit=100):
        self._validate_orphan_bounds(min_age_seconds, limit)
        if self.storage.local_root is None:
            return self._collect_remote_orphans(min_age_seconds=min_age_seconds, limit=limit)
        removed = scanned = 0
        with self.database.connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(729041, 110)")
            cutoff = datetime.now(timezone.utc).timestamp()-min_age_seconds
            with self.storage._directory() as directory, os.scandir(directory) as entries:
                for entry in entries:
                    scanned += 1
                    if scanned > limit*10 or removed>=limit:
                        break
                    temporary = False
                    try:
                        if entry.name.startswith("."):
                            pieces = entry.name.split(".")
                            if len(pieces)!=4 or pieces[-1]!="tmp":
                                continue
                            identity, unique = UUID(pieces[1]), UUID(pieces[2])
                            if entry.name!=f".{identity}.{unique}.tmp":
                                continue
                            temporary = True
                        else:
                            identity = UUID(entry.name)
                            if str(identity)!=entry.name:
                                continue
                    except ValueError:
                        continue
                    if not entry.is_file(follow_symlinks=False) or entry.stat(follow_symlinks=False).st_mtime>cutoff:
                        continue
                    if temporary:
                        os.unlink(entry.name,dir_fd=directory)
                        os.fsync(directory)
                        removed += 1
                        continue
                    referenced=conn.execute("""SELECT p.artifact_id IS NOT NULL
                        AND product.retention_terminal(a.document_id) AS retired
                        FROM product.artifacts a LEFT JOIN product.artifact_purges p ON p.artifact_id=a.id
                        WHERE a.id=%s""",(identity,)).fetchone()
                    if referenced and not referenced["retired"]:
                        continue
                    removed += int(self.storage.delete(identity))
        return {"scanned": min(scanned,limit*10), "removed": removed}

    def collect_remote_orphans_page(self, *, cursor=None, min_age_seconds=3600, limit=100):
        """Explicit operator maintenance only. No automatic loop or scheduled deletion.

        Continue using next_cursor even on a page with no eligible UUIDs. R2
        listings can change between calls; only a returned cursor of None ends
        this pass. Recheck the ledger, grace period and database on every page.
        """
        self._validate_orphan_bounds(min_age_seconds, limit)
        if self.storage.local_root is not None:
            raise ValueError("Paged orphan collection requires remote storage")
        return self._collect_remote_orphans(min_age_seconds=min_age_seconds, limit=limit,
                                            paged=True, cursor=cursor)

    def _collect_remote_orphans(self, *, min_age_seconds, limit, paged=False, cursor=None):
        """One bounded listing of the configured private UUID namespace.

        No object outside this namespace is considered, and the same database
        publication lock protects local and remote garbage collection. A live
        or uncertain database reference always wins over an object's age.
        """
        removed = scanned = 0
        with self.database.connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(729041, 110)")
            cutoff = datetime.now(timezone.utc) - timedelta(seconds=min_age_seconds)
            if paged:
                self.ledger.require_ready()
                binding = conn.execute("SELECT ledger_id FROM product.deletion_ledger_binding WHERE singleton FOR SHARE").fetchone()
                if not binding or binding["ledger_id"] != self.ledger.identity:
                    raise ArtifactStorageError("Orphan collection requires the original deletion ledger")
                # Cap the *listing* at the delete limit so advancing a cursor
                # can never skip the tail of a partly processed service page.
                page = self.storage.list_artifacts_page(limit=limit, cursor=cursor)
                artifacts = page.artifacts
            else:
                artifacts = self.storage.list_artifacts(limit=min(limit * 10, 1000))
            for item in artifacts:
                scanned += 1
                if item.modified_at > cutoff:
                    continue
                referenced = conn.execute("""SELECT p.artifact_id IS NOT NULL
                    AND product.retention_terminal(a.document_id) AS retired
                    FROM product.artifacts a LEFT JOIN product.artifact_purges p ON p.artifact_id=a.id
                    WHERE a.id=%s""", (item.artifact_id,)).fetchone()
                if referenced and not referenced["retired"]:
                    continue
                removed += int(self.storage.delete(item.artifact_id))
                if removed >= limit:
                    break
        if paged:
            return {"scanned": scanned, "removed": removed, "next_cursor": page.next_cursor}
        return {"scanned": scanned, "removed": removed}
