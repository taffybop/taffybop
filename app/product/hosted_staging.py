"""Explicit single-host staging entry point; no provisioning or data preparation.

The API and worker share one private persistent disk and OS identity. Only the
worker loads provider keys; its environment omits the shared configuration's
OIDC/session secrets. This is application separation, not OS credential isolation.
A supervisor stops all children if any exits. Historical local scopes are unused.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from io import StringIO
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import time
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from dotenv import dotenv_values
from pydantic import Field, model_validator
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from app.product.auth import OIDCSettings
from app.product.contracts import Contract
from app.product.database import Database
from app.product.hosted_qualification import read_completed_qualification, target_fingerprint
from app.product.operational_runtime import OperationalRuntime
from app.product.operational_worker import OperationalWorkerConfig
from app.product.storage_configuration import create_artifact_store


class StagingConfigurationError(ValueError):
    """Only fixed safe diagnostics may cross the launcher boundary."""


HASH = r"^[0-9a-f]{64}$"
FIXED = {
    "TAFFYBOP_PRODUCT_MODE": "oidc", "TAFFYBOP_RUNTIME_PROFILE": "disabled",
    "TAFFYBOP_DEPLOYMENT": "staging", "TAFFYBOP_DATABASE_BACKEND": "neon",
    "TAFFYBOP_ARTIFACT_BACKEND": "r2", "TAFFYBOP_OIDC_BROKER": "auth0",
    "TAFFYBOP_EXTRACTION_ENABLED": "false", "TAFFYBOP_EXTRACTION_LIVE_QUALIFIED": "false",
    "PARSER_LATENCY_PREWARM_ENABLED": "false", "TAFFYBOP_DATABASE_CONNECT_ATTEMPTS": "3",
}
VARIABLE = {
    "TAFFYBOP_PUBLIC_ORIGIN", "TAFFYBOP_OIDC_ISSUER", "TAFFYBOP_OIDC_CLIENT_ID",
    "TAFFYBOP_OIDC_CLIENT_SECRET", "TAFFYBOP_OIDC_GOOGLE_CONNECTION",
    "TAFFYBOP_OIDC_EMAIL_CONNECTION", "TAFFYBOP_SESSION_SECRET", "TAFFYBOP_DATABASE_URL",
    "TAFFYBOP_ARTIFACT_ROOT", "TAFFYBOP_DELETION_LEDGER_ROOT", "TAFFYBOP_PROVIDER_LOCK_PATH",
    "TAFFYBOP_R2_ENDPOINT_URL", "TAFFYBOP_R2_BUCKET", "TAFFYBOP_R2_PREFIX",
    "TAFFYBOP_R2_ACCESS_KEY_ID", "TAFFYBOP_R2_SECRET_ACCESS_KEY", "PARSER_UI_DIST_PATH",
}
PROVIDER_KEYS = {"LLAMA_CLOUD_API_KEY", "TAFFYBOP_SARVAM_API_KEY"}
OTHER_KEYS = {"GOOGLE_API_KEY", "GEMINI_API_KEY", "SARVAM_API_KEY"}
NGINX_TEMPLATE = Path("/opt/taffybop/deployment/product/nginx.conf.template")
RELOCATION_PROTOCOL = "taffybop-host-relocation/1"


def private_bytes(path: Path, maximum=2 * 1024 * 1024):
    if not path.is_absolute() or ".." in path.parts:
        raise StagingConfigurationError("Use absolute private configuration paths")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_uid != os.getuid() or not 0 < info.st_size <= maximum):
                raise ValueError()
            return stream.read(maximum + 1)
    except (OSError, ValueError):
        raise StagingConfigurationError("Required private configuration is missing or unsafe") from None


def private_directory(path: Path):
    if not path.is_absolute() or ".." in path.parts or path.resolve() != path:
        raise StagingConfigurationError("Persistent directories must be absolute without links")
    try:
        info = path.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError()
    except (OSError, ValueError):
        raise StagingConfigurationError("Prepare the owner-private persistent directories first") from None


class RelocationConfig(Contract):
    source_database_host: str
    source_ledger_root: Path
    manifest_file: Path
    manifest_sha256: str = Field(pattern=HASH)
    check_file: Path
    evidence_file: Path
    evidence_sha256: str | None = Field(default=None, pattern=HASH)

    @model_validator(mode="after")
    def paths(self):
        for path in (self.source_ledger_root, self.manifest_file, self.check_file, self.evidence_file):
            if not path.is_absolute() or ".." in path.parts:
                raise ValueError("Relocation paths must be absolute")
        if self.check_file == self.evidence_file:
            raise ValueError("Relocation checks must be separate immutable files")
        return self


class StagingConfig(Contract):
    version: Literal[1] = 1
    env_file: Path
    env_sha256: str = Field(pattern=HASH)
    qualification_file: Path
    qualification_sha256: str = Field(pattern=HASH)
    schema_extensions: dict[str, str] | None = None
    persistent_root: Path
    ledger_identity: UUID
    relocation: RelocationConfig | None = None
    callback_urls: tuple[str, ...]
    logout_urls: tuple[str, ...]
    llama_policy_id: UUID
    sarvam_policy_id: UUID
    account_evidence_paths: dict[str, Path]
    provider_keys_file: Path
    wake_path: Path
    port: int = Field(default=8080, ge=1024, le=65535, strict=True)
    api_port: Literal[8081] = 8081

    @model_validator(mode="after")
    def boundaries(self):
        for path in (self.env_file, self.qualification_file, self.persistent_root,
                     self.provider_keys_file, self.wake_path, *self.account_evidence_paths.values()):
            if not path.is_absolute() or ".." in path.parts:
                raise ValueError("Staging paths must be absolute")
        if not self.wake_path.is_relative_to(self.persistent_root):
            raise ValueError("Worker notification must be on the persistent disk")
        if self.port == self.api_port:
            raise ValueError("The edge and private API need separate ports")
        worker_config(self)
        return self


def worker_config(config):
    return OperationalWorkerConfig(llama_policy_id=config.llama_policy_id,
        sarvam_policy_id=config.sarvam_policy_id, account_evidence_paths=config.account_evidence_paths,
        wake_path=config.wake_path, recovery_seconds=3600)


def load_config(path: Path, *, relocation_preflight=False):
    """Offline validation; this does not create files, grants or network traffic."""
    try:
        config = StagingConfig.model_validate_json(private_bytes(path, 65536))
        raw = private_bytes(config.env_file, 65536)
        if sha256(raw).hexdigest() != config.env_sha256:
            raise ValueError()
        if sha256(private_bytes(config.qualification_file)).hexdigest() != config.qualification_sha256:
            raise ValueError()
        values = dotenv_values(stream=StringIO(raw.decode()), interpolate=False)
        if (set(values) != set(FIXED) | VARIABLE or any(values.get(k) != v for k, v in FIXED.items())
                or any(not isinstance(v, str) or not v for v in values.values())):
            raise ValueError()
        settings = OIDCSettings.from_env(values)
        origin = urlsplit(settings.origin)
        if (origin.port is not None or origin.hostname in {"localhost", "localhost.localdomain"}
                or not origin.hostname or "." not in origin.hostname or origin.hostname.endswith(".localhost")):
            raise ValueError()
        if (len(origin.hostname) > 253 or settings.origin != "https://" + origin.hostname
                or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+", origin.hostname)):
            raise ValueError()
        try:
            ip_address(origin.hostname)
        except ValueError:
            pass
        else:
            raise ValueError()
        if (config.callback_urls != (settings.origin + "/auth/callback",)
                or config.logout_urls != (settings.origin + "/",)):
            raise ValueError()
        private_directory(config.persistent_root)
        provider_lock = Path(values["TAFFYBOP_PROVIDER_LOCK_PATH"])
        state_root = provider_lock.parent
        if (state_root == config.persistent_root or any(state_root == other or state_root.is_relative_to(other)
                or other.is_relative_to(state_root) for other in (settings.artifact_root, settings.deletion_ledger_root))):
            raise ValueError()
        for directory in (settings.artifact_root, settings.deletion_ledger_root,
                          config.wake_path.parent, provider_lock.parent):
            if not directory.is_relative_to(config.persistent_root):
                raise ValueError()
            private_directory(directory)
        # Do not let LocalDeletionLedger construction initialize a missing mount.
        fd = os.open(settings.deletion_ledger_root / ".ledger-id", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                    or UUID(stream.read(64).decode()) != config.ledger_identity):
                raise ValueError()
        if (settings.deletion_ledger_root / ".importing").exists():
            raise ValueError()
        if (provider_lock in {config.wake_path, config.persistent_root / "supervisor.lock"}
                or not provider_lock.is_absolute() or ".." in provider_lock.parts):
            raise ValueError()
        if not Path(values["PARSER_UI_DIST_PATH"]).joinpath("index.html").is_file():
            raise ValueError()
        Database.from_env(values)
        create_artifact_store(settings.artifact_root, environ=values)
        if config.relocation is None:
            if relocation_preflight:
                raise ValueError()
            read_completed_qualification(config.qualification_file, values,
                                         schema_extensions=config.schema_extensions)
        else:
            source = source_qualified_environment(config, values)
            read_completed_qualification(config.qualification_file, source,
                                         schema_extensions=config.schema_extensions)
            if sha256(private_bytes(config.relocation.manifest_file)).hexdigest() != config.relocation.manifest_sha256:
                raise ValueError()
            if not relocation_preflight:
                require_relocation_evidence(config, values)
        return config, dict(values)
    except Exception:
        raise StagingConfigurationError("Hosted staging configuration or exact-target qualification is invalid") from None


def source_qualified_environment(config, values):
    """Only ledger path and a same-Neon-endpoint pooler suffix may relocate.

    Database name/user and every R2 namespace component stay exactly the same;
    the original immutable qualification is checked against this derived source.
    """
    relocation = config.relocation
    target = conninfo_to_dict(values["TAFFYBOP_DATABASE_URL"])
    original = relocation.source_database_host
    def endpoint(host):
        first, separator, domain = host.partition(".")
        return first.removesuffix("-pooler") + separator + domain
    if (original != original.lower() or endpoint(original) != endpoint(target["host"])
            or original not in {target["host"], target["host"].replace("-pooler.", ".", 1),
                               target["host"].replace(".", "-pooler.", 1)}):
        raise StagingConfigurationError("Relocation cannot change the qualified Neon endpoint")
    source = {**values, "TAFFYBOP_DATABASE_URL": make_conninfo(**(target | {"host": original})),
              "TAFFYBOP_DELETION_LEDGER_ROOT": str(relocation.source_ledger_root)}
    Database.from_env(source)
    return source


def relocation_binding(config, values):
    return {"protocol": RELOCATION_PROTOCOL,
        "source_qualification_sha256": config.qualification_sha256,
        "source_target_fingerprint": target_fingerprint(source_qualified_environment(config, values)),
        "destination_target_fingerprint": target_fingerprint(values),
        "ledger_identity": str(config.ledger_identity),
        "manifest_sha256": config.relocation.manifest_sha256}


def require_relocation_evidence(config, values):
    relocation = config.relocation
    raw = private_bytes(relocation.evidence_file)
    if not relocation.evidence_sha256 or sha256(raw).hexdigest() != relocation.evidence_sha256:
        raise StagingConfigurationError("Pin the completed destination relocation evidence first")
    value = json.loads(raw)
    checked_raw = private_bytes(relocation.check_file)
    checked = json.loads(checked_raw)
    binding = relocation_binding(config, values)
    expected = migration_checksums()
    required = {"database_tls", "schema_match", "ledger_binding", "private_tree_bytes", "r2_ready"}
    for entry, phase in ((checked, "checked"), (value, "reopened")):
        if (any(entry.get(key) != item for key, item in binding.items()) or entry.get("phase") != phase
                or entry.get("migration_sha256") != expected or not required.issubset(entry.get("checks", []))
                or type(entry.get("process_id")) is not int or entry["process_id"] <= 0):
            raise StagingConfigurationError("Destination relocation evidence is incomplete or changed")
    if (value["process_id"] == checked["process_id"]
            or value.get("previous_check_sha256") != sha256(checked_raw).hexdigest()):
        raise StagingConfigurationError("Destination storage must reopen in a separate process")


def verify_transferred_tree(config, values):
    """Validate the operator's byte manifest without copying or changing files."""
    manifest = json.loads(private_bytes(config.relocation.manifest_file))
    expected_roots = sorted(str(Path(values[key]).relative_to(config.persistent_root)) for key in
                            ("TAFFYBOP_DELETION_LEDGER_ROOT",))
    expected_roots.append(str(Path(values["TAFFYBOP_PROVIDER_LOCK_PATH"]).parent.relative_to(config.persistent_root)))
    expected_roots.sort()
    if (manifest.get("version") != 1 or manifest.get("ledger_identity") != str(config.ledger_identity)
            or manifest.get("tree_roots") != expected_roots or not isinstance(manifest.get("files"), dict)):
        raise StagingConfigurationError("Transferred state manifest has the wrong identity or scope")
    provider_lock = Path(values["TAFFYBOP_PROVIDER_LOCK_PATH"])
    required_files = {str(Path(values["TAFFYBOP_DELETION_LEDGER_ROOT"]).relative_to(config.persistent_root) / ".ledger-id"),
        str(provider_lock.relative_to(config.persistent_root)),
        str(provider_lock.with_name(provider_lock.name + ".activity.json").relative_to(config.persistent_root))}
    if not required_files.issubset(manifest["files"]):
        raise StagingConfigurationError("Transfer the existing deletion identity and provider fence")
    found = {}
    for relative in expected_roots:
        root = config.persistent_root / relative
        for directory, directories, files in os.walk(root, followlinks=False):
            for name in directories:
                private_directory(Path(directory) / name)
            for name in files:
                path = Path(directory) / name
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                        raise StagingConfigurationError("Transferred state must remain owner-private")
                    digest = sha256()
                    while chunk := stream.read(1024 * 1024):
                        digest.update(chunk)
                found[str(path.relative_to(config.persistent_root))] = {"sha256": digest.hexdigest(), "size": info.st_size}
    if found != manifest["files"]:
        raise StagingConfigurationError("Transferred ledger or provider state bytes changed")


def migration_checksums():
    return {p.name: sha256(p.read_bytes()).hexdigest()
            for p in Path(__file__).with_name("migrations").glob("[0-9][0-9][0-9]_*.sql")}


def storage_preflight(config, values):
    """Bounded read-only destination checks: one DB connection and one R2 HEAD."""
    database = Database.from_env(values)
    expected = migration_checksums()
    with database.connect() as connection:
        connection.execute("SET TRANSACTION READ ONLY")
        connection.execute("SET LOCAL statement_timeout = '5s'")
        if connection.pgconn.ssl_in_use is not True:
            raise StagingConfigurationError("Destination database must use verified TLS")
        actual = {row["version"]: row["sha256"] for row in connection.execute(
            "SELECT version,sha256 FROM product.schema_migrations")}
        binding = connection.execute("SELECT ledger_id FROM product.deletion_ledger_binding WHERE singleton").fetchone()
    if actual != expected or not binding or binding["ledger_id"] != config.ledger_identity:
        raise StagingConfigurationError("Destination schema or ledger binding changed")
    create_artifact_store(Path(values["TAFFYBOP_ARTIFACT_ROOT"]), environ=values).check_ready()
    return expected


def write_new_evidence(path, value):
    private_directory(path.parent)
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return sha256(raw).hexdigest()


def relocation_preflight(config, values, phase):
    """Two explicit processes; append new evidence, never edit the old proof."""
    if phase not in {"handover-check", "handover-reopen"} or config.relocation is None:
        raise StagingConfigurationError("Use an explicit relocation configuration")
    relocation = config.relocation
    target = relocation.check_file if phase == "handover-check" else relocation.evidence_file
    if target.exists():
        raise StagingConfigurationError("Existing relocation evidence cannot be overwritten or retried")
    previous = None
    if phase == "handover-reopen":
        previous = private_bytes(relocation.check_file)
        checked = json.loads(previous)
        if (checked.get("process_id") == os.getpid() or checked.get("phase") != "checked"
                or any(checked.get(k) != v for k, v in relocation_binding(config, values).items())):
            raise StagingConfigurationError("Reopen the same transfer in a fresh process")
    verify_transferred_tree(config, values)
    # Reserve this one read attempt durably before opening a hosted connection.
    # An ambiguous failure requires review; rerunning cannot silently add calls.
    write_new_evidence(target.with_name(target.name + ".attempt.json"),
                       relocation_binding(config, values) | {"phase": phase, "process_id": os.getpid()})
    migrations = storage_preflight(config, values)
    value = relocation_binding(config, values) | {
        "phase": "checked" if phase == "handover-check" else "reopened",
        "process_id": os.getpid(), "checked_at": datetime.now(timezone.utc).isoformat(),
        "migration_sha256": migrations,
        "checks": ["database_tls", "schema_match", "ledger_binding", "private_tree_bytes", "r2_ready"],
        "provider_calls": 0, "r2_head_requests": 1}
    if previous is not None:
        value["previous_check_sha256"] = sha256(previous).hexdigest()
    return {"phase": value["phase"], "evidence_sha256": write_new_evidence(target, value),
            "provider_calls": 0, "r2_head_requests": 1}


class HostedRuntime(OperationalRuntime):
    """Verified users may sign in; ordinary sign-in never allocates paid capacity."""

    def ensure_owner(self, owner):
        with self.database.connect() as connection:
            connection.execute("SET TRANSACTION READ ONLY")
            profile = connection.execute(
                "SELECT email_verified FROM product.identity_profiles WHERE owner_key=%s", (owner,)).fetchone()
            if not profile or profile["email_verified"] is not True:
                raise ValueError("A verified account is required")

    def prepare_existing_owners(self):
        raise StagingConfigurationError("Assign reviewed plans explicitly; startup does not grant allowances")


def sanitized_environment(environ):
    return {key: value for key, value in environ.items()
            if not key.startswith(("TAFFYBOP_", "PARSER_", "LLAMA_", "AWS_", "PG"))
            and key not in OTHER_KEYS}


def install_environment(values, *, worker=False):
    clean = sanitized_environment(os.environ)
    selected = dict(values)
    if worker:
        selected = {key: value for key, value in selected.items()
                    if not key.startswith("TAFFYBOP_OIDC_")
                    and key not in {"TAFFYBOP_SESSION_SECRET", "TAFFYBOP_PUBLIC_ORIGIN"}}
        selected["TAFFYBOP_RUNTIME_PROFILE"] = "product_worker_local"
    os.environ.clear()
    os.environ.update(clean | selected)


def create_application(config, values):
    install_environment(values)
    from app.product.server import create_product_app
    application = create_product_app()
    application.state.product_operational_runtime = HostedRuntime(Database.from_env(values),
        llama_policy_id=config.llama_policy_id, sarvam_policy_id=config.sarvam_policy_id,
        wake_path=config.wake_path)
    return application


def validate_readiness(application):
    """Read existing state only; never migrate or bind a fresh deletion ledger."""
    service = application.state.product_api_service
    if service is None or service.repository.deletion_ledger is None:
        raise StagingConfigurationError("Product storage is not configured")
    repository = service.repository
    repository.deletion_ledger.require_ready()
    repository.storage.check_ready()
    expected = {p.name: sha256(p.read_bytes()).hexdigest()
                for p in Path(__file__).with_name("migrations").glob("[0-9][0-9][0-9]_*.sql")}
    with repository.database.connect() as connection:
        connection.execute("SET TRANSACTION READ ONLY")
        connection.execute("SET LOCAL statement_timeout = '5s'")
        actual = {row["version"]: row["sha256"] for row in connection.execute(
            "SELECT version,sha256 FROM product.schema_migrations")}
        binding = connection.execute("SELECT ledger_id FROM product.deletion_ledger_binding WHERE singleton").fetchone()
    if actual != expected or not binding or binding["ledger_id"] != repository.deletion_ledger.identity:
        raise StagingConfigurationError("The existing schema or deletion ledger does not match this release")


def read_provider_keys(path):
    values = dotenv_values(stream=StringIO(private_bytes(path, 65536).decode()), interpolate=False)
    if (set(values) != PROVIDER_KEYS or any(not isinstance(v, str) or not v or len(v) > 4096
            or any(ord(c) < 33 or ord(c) > 126 for c in v) for v in values.values())):
        raise StagingConfigurationError("Use the original dedicated private provider credentials")
    return values


@contextmanager
def supervisor_lock(root):
    """Same disk, same inode: a second supervised deployment cannot start here."""
    import fcntl
    fd = os.open(root / "supervisor.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise StagingConfigurationError("Unsafe supervisor lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def stop_children(children, *, grace_seconds=25):
    """Signal only child processes we created; never kill a saved/stale PID."""
    for child in children:
        if child.poll() is None:
            child.terminate()
    deadline = time.monotonic() + grace_seconds
    for child in children:
        try:
            child.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def nginx_configuration(config, values):
    """Only checked DNS host and integer port enter the shipped nginx template."""
    source = NGINX_TEMPLATE.read_text()
    tokens = set(re.findall(r"__TAFFYBOP_[A-Z_]+__", source))
    if tokens != {"__TAFFYBOP_HOST__", "__TAFFYBOP_PORT__"}:
        raise StagingConfigurationError("The shipped reverse proxy template is invalid")
    source = source.replace("__TAFFYBOP_HOST__", urlsplit(values["TAFFYBOP_PUBLIC_ORIGIN"]).hostname)
    source = source.replace("__TAFFYBOP_PORT__", str(config.port))
    target = config.persistent_root / "nginx.conf"
    temporary = config.persistent_root / (".nginx-" + str(os.getpid()))
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(source)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def supervise(config, path, values):
    stopping = False
    def stop(signum, frame):
        nonlocal stopping
        stopping = True
    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        with supervisor_lock(config.persistent_root):
            # No child exists until current storage/schema/ledger checks pass.
            # The worker repeats this gate for its standalone entry point.
            storage_preflight(config, values)
            if stopping:
                return 0
            proxy_config = nginx_configuration(config, values)
            children = []
            try:
                for command in ("api", "worker"):
                    if stopping:
                        return 0
                    children.append(subprocess.Popen([sys.executable, "-m", "app.product.hosted_staging",
                        command, "--config", str(path)], env=sanitized_environment(os.environ), start_new_session=True))
                if stopping:
                    return 0
                children.append(subprocess.Popen(["/usr/sbin/nginx", "-c", str(proxy_config), "-g", "daemon off;"],
                    env=sanitized_environment(os.environ), start_new_session=True))
                while not stopping:
                    if any(child.poll() is not None for child in children):
                        return 1
                    time.sleep(0.25)
                return 0
            finally:
                stop_children(children)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


async def run_worker(config, values):
    from app.product.operational_worker import OperationalWorker
    install_environment(values, worker=True)
    storage_preflight(config, values)
    os.environ.update(read_provider_keys(config.provider_keys_file))
    worker = OperationalWorker(Database.from_env(values), Path(values["TAFFYBOP_ARTIFACT_ROOT"]),
        Path(values["TAFFYBOP_DELETION_LEDGER_ROOT"]), worker_config(config), environ=dict(os.environ))
    stopping = False
    def stop():
        nonlocal stopping
        stopping = True
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop)
    try:
        await worker.watch(stop_requested=lambda: stopping)
    finally:
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(sig)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("validate", "check", "serve", "api", "worker",
                                            "handover-check", "handover-reopen"))
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        handover = args.command in {"handover-check", "handover-reopen"}
        config, values = load_config(args.config, relocation_preflight=handover)
        if handover:
            print(json.dumps(relocation_preflight(config, values, args.command)))
        elif args.command == "validate":
            print(json.dumps({"configuration_valid": True, "provider_calls": 0, "network_calls": 0}))
        elif args.command == "serve":
            return supervise(config, args.config, values)
        elif args.command == "worker":
            asyncio.run(run_worker(config, values))
        else:
            storage_preflight(config, values)
            application = create_application(config, values)
            validate_readiness(application)
            if args.command == "check":
                print(json.dumps({"storage_ready": True, "provider_calls": 0}))
            else:
                import uvicorn
                uvicorn.run(application, host="127.0.0.1", port=config.api_port, workers=1,
                    proxy_headers=True, forwarded_allow_ips="127.0.0.1",
                    access_log=False, log_level="critical", timeout_graceful_shutdown=20)
        return 0
    except Exception as exc:
        print(json.dumps({"staging_error_type": type(exc).__name__}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
