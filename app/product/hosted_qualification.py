"""Explicit, finite hosted-storage qualification using authored data only.

This command never provisions resources, migrates a database, imports customer
data, or calls a parsing/model provider. Run each phase as a separate process:
prepare -> run -> reopen -> cleanup. Any failed or interrupted phase requires
manual reconciliation; it cannot be retried using the same scope.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from typing import Mapping
from uuid import UUID, uuid4

from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from app.product.contracts import Artifact, Document, PageSection, ParseResult, ParseSettings
from app.product.database import Database
from app.product.repository import ProductRepository, ResourceNotFound
from app.product.retention import (
    LocalDeletionLedger, ResourcePolicy, RetentionManager,
    assign_resource_policy, register_resource_policy,
)
from app.product.storage import ArtifactConflictError, ArtifactNotFoundError
from app.product.storage_configuration import create_artifact_store


# Two of the proposal's twenty calls remain for the product readiness checks.
MAX_REQUESTS = 18
MAX_BYTES = 1024 * 1024
MAX_OBJECTS = 3
RAW = b'{ "qualification": "authored synthetic bytes; no provider call", "values": [1, 2] }\n'
CONFLICT = b"Authored conflicting bytes; this write must be rejected.\n"


def authored_pdf() -> bytes:
    """One small valid page; no external file or customer content is read."""
    content = b"BT /F1 12 Tf 30 100 Td (TaffyBop authored storage qualification) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 150] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    body, offsets = b"%PDF-1.4\n", [0]
    for index, value in enumerate(objects, 1):
        offsets.append(len(body))
        body += str(index).encode() + b" 0 obj\n" + value + b"\nendobj\n"
    start = len(body)
    body += b"xref\n0 6\n0000000000 65535 f \n"
    body += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets[1:])
    return body + f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode()


class QualificationError(RuntimeError):
    """Only a fixed, non-secret error code may be surfaced by the CLI."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def target_fingerprint(env: Mapping[str, str]) -> str:
    """Bind evidence to endpoints, namespace and ledger, never to secret values."""
    if env.get("TAFFYBOP_DATABASE_BACKEND") != "neon" or env.get("TAFFYBOP_ARTIFACT_BACKEND") != "r2":
        raise QualificationError("hosted_backends_required")
    database = Database.from_env(env)  # Offline TLS/endpoint validation.
    parameters = conninfo_to_dict(database._dsn)
    ledger = Path(env.get("TAFFYBOP_DELETION_LEDGER_ROOT", ""))
    if not ledger.is_absolute():
        raise QualificationError("absolute_ledger_root_required")
    target = {"database": {key: parameters[key] for key in ("host", "dbname", "user")},
              "r2": {key: env.get(key, "") for key in (
                  "TAFFYBOP_R2_ENDPOINT_URL", "TAFFYBOP_R2_BUCKET", "TAFFYBOP_R2_PREFIX")},
              "ledger_root": str(ledger)}
    return sha256(json.dumps(target, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _private_read(path: Path) -> dict:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 65536):
            raise QualificationError("private_scope_required")
        value = json.load(stream)
    if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1:
        raise QualificationError("invalid_scope")
    return value


def _write(path: Path, value: dict) -> None:
    temporary = path.with_name(".qualification-" + uuid4().hex)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _scope_lock(path: Path):
    if not path.is_absolute() or not path.parent.is_dir() or path.parent.is_symlink():
        raise QualificationError("absolute_existing_scope_directory_required")
    fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise QualificationError("private_scope_lock_required")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise QualificationError("scope_already_running") from None
        yield
    finally:
        os.close(fd)


def prepare_scope(path: Path, env: Mapping[str, str]) -> dict:
    """Offline preparation only. Does not instantiate a service client."""
    fingerprint = target_fingerprint(env)
    now, identity = _now(), uuid4()
    value = {"version": 1, "run_id": str(identity), "target_fingerprint": fingerprint,
             "created_at": now.isoformat(), "expires_at": (now + timedelta(hours=24)).isoformat(),
             "phase": "prepared", "live": False, "requests": [], "checks": [],
             "objects": [], "put_bytes_reserved": 0, "documents": [],
             "limits": {"requests": MAX_REQUESTS, "bytes": MAX_BYTES, "objects": MAX_OBJECTS},
             "owners": [f"hosted-qualification:{identity}:a", f"hosted-qualification:{identity}:b"]}
    with _scope_lock(path):
        # Never overwrite an existing finite authorization or evidence record.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        _write(path, value)
    return value


class _BoundedClient:
    """Conservatively reserve each S3 service call before dispatch.

    The underlying production adapter disables retries. A before-send guard also
    rejects any second HTTP attempt, including retries introduced by SDK hooks.
    A failed/uncertain call still consumes its reservation permanently.
    """
    _METHODS = {"head_bucket", "put_object", "get_object", "head_object", "delete_object"}

    def __init__(self, client, state: dict, path: Path, bucket: str, prefix: str):
        self.client, self.state, self.path = client, state, path
        self.bucket, self.prefix, self.pending = bucket, prefix, None
        client.meta.events.register_first("before-send.s3", self._before_send)

    def _before_send(self, **kwargs):
        if self.pending is None or self.pending.get("dispatched"):
            raise QualificationError("unplanned_http_attempt")
        if datetime.fromisoformat(self.state["expires_at"]) <= _now():
            raise QualificationError("qualification_expired")
        self.pending["dispatched"] = True
        _write(self.path, self.state)

    def __getattr__(self, method):
        if method not in self._METHODS:
            raise QualificationError("unplanned_storage_operation")

        def call(**kwargs):
            if datetime.fromisoformat(self.state["expires_at"]) <= _now():
                raise QualificationError("qualification_expired")
            if kwargs.get("Bucket") != self.bucket or len(self.state["requests"]) >= MAX_REQUESTS:
                raise QualificationError("storage_request_bound")
            artifact = None
            if method != "head_bucket":
                key = kwargs.get("Key", "")
                try:
                    artifact = str(UUID(key.removeprefix(self.prefix + "/")))
                except (ValueError, AttributeError):
                    raise QualificationError("storage_scope_mismatch") from None
                if key != f"{self.prefix}/{artifact}":
                    raise QualificationError("storage_scope_mismatch")
                if artifact not in self.state["objects"]:
                    if method != "put_object" or len(self.state["objects"]) >= MAX_OBJECTS:
                        raise QualificationError("storage_object_bound")
                    self.state["objects"].append(artifact)
            if method == "put_object":
                body = kwargs.get("Body")
                if body not in (authored_pdf(), RAW, CONFLICT) or kwargs.get("IfNoneMatch") != "*":
                    raise QualificationError("authored_bytes_required")
                reserved = self.state["put_bytes_reserved"] + len(body)
                if reserved > MAX_BYTES:
                    raise QualificationError("storage_byte_bound")
                self.state["put_bytes_reserved"] = reserved
            entry = {"operation": method, "artifact_id": artifact, "reserved_at": _now().isoformat(),
                     "dispatched": False, "returned": False}
            self.state["requests"].append(entry)
            _write(self.path, self.state)
            self.pending = entry
            try:
                result = getattr(self.client, method)(**kwargs)
                entry["returned"] = True
                return result
            except Exception as exc:
                # No exception text, response body, URL or credential is retained.
                entry["error_type"] = type(exc).__name__
                raise
            finally:
                self.pending = None
                _write(self.path, self.state)

        return call


def _database_checks(database: Database, *, require_tls: bool, empty: bool) -> dict:
    expected = {p.name: sha256(p.read_bytes()).hexdigest()
                for p in Path(__file__).with_name("migrations").glob("[0-9][0-9][0-9]_*.sql")}
    with database.connect() as conn:
        if require_tls and not conn.pgconn.ssl_in_use:
            raise QualificationError("verified_database_tls_required")
        actual = {r["version"]: r["sha256"] for r in conn.execute(
            "SELECT version,sha256 FROM product.schema_migrations")}
        if actual != expected:
            raise QualificationError("explicit_migration_required")
        if empty:
            for row in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname='product'").fetchall():
                name = row["tablename"]
                if name in {"schema_migrations", "worker_control"}:
                    continue
                if conn.execute(sql.SQL("SELECT EXISTS(SELECT 1 FROM product.{}) AS present").format(
                        sql.Identifier(name))).fetchone()["present"]:
                    raise QualificationError("empty_qualification_database_required")
    return {"migration_count": len(expected), "migration_sha256": expected, "database_tls": require_tls}


def _runtime(env, state, path):
    database = Database.from_env(env)
    store = create_artifact_store(Path(env.get("TAFFYBOP_ARTIFACT_ROOT", "/unused-hosted-artifacts")), environ=env)
    store._client = _BoundedClient(store._client, state, path, store.bucket, store.prefix)
    return database, store, True


def _deny(action):
    try:
        action()
    except ResourceNotFound:
        return
    raise QualificationError("ownership_or_revocation_check_failed")


def _read_checks(repo, state, *, read_source=True):
    owner, foreign = state["owners"]
    document = Document.model_validate(state["documents"][0])
    result = ParseResult.model_validate(state["result"])
    if (repo.get_document(owner, document.id) != document
            or repo.get_parse_result(owner, result.id) != result
            or (read_source and repo.read_artifact(owner, document.source.id) != authored_pdf())
            or repo.read_artifact(owner, result.raw.id) != RAW):
        raise QualificationError("persistence_or_byte_check_failed")
    for read, identity in ((repo.get_document, document.id), (repo.get_parse_result, result.id),
                           (repo.read_artifact, document.source.id), (repo.read_artifact, result.raw.id)):
        _deny(lambda read=read, identity=identity: read(foreign, identity))
    if repo.job_evidence_kind(owner, result.job_id) != "unverified":
        raise QualificationError("synthetic_result_mislabeled")


def execute_phase(path: Path, env: Mapping[str, str], phase: str) -> dict:
    expected = {"run": "prepared", "reopen": "run_complete", "cleanup": "reopen_complete"}
    if phase not in expected:
        raise QualificationError("invalid_phase")
    with _scope_lock(path):
        state = _private_read(path)
        if state["target_fingerprint"] != target_fingerprint(env):
            raise QualificationError("target_configuration_changed")
        if state["phase"] != expected[phase]:
            raise QualificationError("phase_already_used_or_reconciliation_required")
        if datetime.fromisoformat(state["expires_at"]) <= _now():
            raise QualificationError("qualification_expired")
        state["phase"] = phase + "_running"
        state.setdefault("phase_processes", {})[phase] = os.getpid()
        _write(path, state)
        try:
            database, store, live = _runtime(env, state, path)
            if live and phase == "reopen" and state["phase_processes"].get("run") == os.getpid():
                raise QualificationError("separate_reopening_process_required")
            state.update(_database_checks(database, require_tls=live, empty=phase == "run"))
            state["live"] = live
            ledger = LocalDeletionLedger(Path(env["TAFFYBOP_DELETION_LEDGER_ROOT"]))
            repo = ProductRepository(database, store, enforce_resource_limits=True, deletion_ledger=ledger)
            owner, foreign = state["owners"]
            if phase == "run":
                store.check_ready()
                policy_id = "hq-" + UUID(state["run_id"]).hex
                register_resource_policy(database, ResourcePolicy(policy_id=policy_id, version=1,
                    max_storage_bytes=MAX_BYTES, max_templates=0, retention_days=1))
                for principal in (owner, foreign):
                    assign_resource_policy(database, principal, policy_id, 1)
                document = repo.create_document(owner, display_name="authored-storage-qualification.pdf",
                    media_type="application/pdf", data=authored_pdf(), page_count=1)
                state["documents"].append(document.model_dump(mode="json"))
                _write(path, state)
                settings = ParseSettings(mode="cost_effective", requested_version="2026-09-28")
                job = repo.enqueue_parse(owner, document.id, idempotency_key="hosted-qualification-" + state["run_id"], settings=settings)
                result = ParseResult(id=uuid4(), document_id=document.id, job_id=job.id,
                    created_at=_now(), settings=settings,
                    raw=Artifact(id=uuid4(), sha256=sha256(RAW).hexdigest(), size_bytes=len(RAW), media_type="application/json"),
                    markdown=PageSection(state="not_returned"), text=PageSection(state="not_returned"),
                    warnings=("Authored storage qualification only; no provider execution or quality evidence.",))
                repo.save_parse_result(owner, result, RAW)
                state["result"] = result.model_dump(mode="json")
                _write(path, state)
                store.put(document.source.id, authored_pdf())
                try:
                    store.put(document.source.id, CONFLICT)
                except ArtifactConflictError:
                    pass
                else:
                    raise QualificationError("immutable_conflict_not_rejected")
                # The same-byte conditional PUT already read and hashed the
                # complete source. Avoid a redundant service read here.
                _read_checks(repo, state, read_source=False)
                state["checks"] += ["schema_match", "bucket_access", "immutable_same_bytes", "immutable_conflict",
                                    "exact_source_and_raw_bytes", "foreign_owner_denied", "authored_result_unverified"]
            elif phase == "reopen":
                _read_checks(repo, state)
                state["checks"].append("fresh_process_repository_reopening")
            else:
                document = Document.model_validate(state["documents"][0])
                # The normal retention sweep is global. Refuse any foreign data
                # before invoking it, and the object guard is a second boundary.
                with database.connect() as conn:
                    ids = {r["id"] for r in conn.execute("SELECT id FROM product.documents")}
                    if ids != {document.id}:
                        raise QualificationError("cleanup_database_contains_other_documents")
                repo.delete_document(owner, document.id)
                _deny(lambda: repo.read_artifact(owner, document.source.id))
                result = RetentionManager(repo).sweep(limit=1)
                if result["purged_documents"] != 1 or result["purged_artifacts"] != 2 or result["pending_documents"]:
                    raise QualificationError("cleanup_incomplete")
                for artifact in (document.source, ParseResult.model_validate(state["result"]).raw):
                    try:
                        store.get(artifact.id, sha256=artifact.sha256, size_bytes=artifact.size_bytes)
                    except ArtifactNotFoundError:
                        pass
                    else:
                        raise QualificationError("purged_object_still_accessible")
                if ledger.get(document.id) is None:
                    raise QualificationError("deletion_ledger_missing")
                state["checks"] += ["owner_access_revoked", "terminal_source_and_raw_purged", "deletion_ledger_preserved"]
            state["phase"] = "complete" if phase == "cleanup" else phase + "_complete"
        except Exception as exc:
            state["phase"] = "needs_reconciliation"
            state["failure"] = {"phase": phase, "error_type": type(exc).__name__}
            _write(path, state)
            raise QualificationError("qualification_failed_reconcile_saved_scope") from None
        state["updated_at"] = _now().isoformat()
        _write(path, state)
        return state


def read_completed_qualification(path: Path, env: Mapping[str, str], *, schema_extensions=None) -> dict:
    """Offline launcher gate; completed evidence is not a new call allowance."""
    state = _private_read(path)
    expected = {p.name: sha256(p.read_bytes()).hexdigest()
                for p in Path(__file__).with_name("migrations").glob("[0-9][0-9][0-9]_*.sql")}
    qualified_schema = state.get("migration_sha256")
    if schema_extensions is not None:
        # A separately pinned additive upgrade does not rewrite historical
        # qualification or imply that its earlier run tested the new schema.
        if (not isinstance(qualified_schema, dict) or not qualified_schema
                or not isinstance(schema_extensions, dict) or not schema_extensions
                or set(qualified_schema) & set(schema_extensions)
                or any(name <= max(qualified_schema) for name in schema_extensions)):
            raise QualificationError("invalid_qualified_schema_extension")
        qualified_schema = {**qualified_schema, **schema_extensions}
    processes = state.get("phase_processes", {})
    checks = {"schema_match", "bucket_access", "immutable_same_bytes", "immutable_conflict",
              "exact_source_and_raw_bytes", "foreign_owner_denied", "authored_result_unverified",
              "fresh_process_repository_reopening", "owner_access_revoked",
              "terminal_source_and_raw_purged", "deletion_ledger_preserved"}
    if (state.get("phase") != "complete" or state.get("live") is not True
            or state.get("target_fingerprint") != target_fingerprint(env)
            or state.get("database_tls") is not True or qualified_schema != expected
            or not processes.get("run") or not processes.get("reopen")
            or processes["run"] == processes["reopen"]
            or not 16 <= len(state.get("requests", [])) <= MAX_REQUESTS
            or not checks.issubset(state.get("checks", []))):
        raise QualificationError("completed_hosted_qualification_required")
    return state


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "run", "reopen", "cleanup"))
    parser.add_argument("--scope", required=True, type=Path)
    parser.add_argument("--env-file", type=Path, help="Absolute owner-private hosted development configuration; never shell-sourced")
    args = parser.parse_args()
    try:
        if args.env_file is not None:
            # Late import avoids a cycle with the launcher's completed-evidence
            # gate. Its strict parser disables dotenv interpolation and never
            # executes the configuration text or changes process environment.
            from app.product.hosted_development import load_configuration
            environment = load_configuration(args.env_file)
        else:
            environment = os.environ
        state = prepare_scope(args.scope, environment) if args.phase == "prepare" else execute_phase(args.scope, environment, args.phase)
    except Exception as exc:
        code = str(exc) if isinstance(exc, QualificationError) else "qualification_configuration_or_scope_error"
        print(json.dumps({"status": "blocked", "code": code}))
        return 2
    print(json.dumps({"phase": state["phase"], "live": state["live"],
                      "requests_reserved": len(state["requests"]), "checks": state["checks"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
