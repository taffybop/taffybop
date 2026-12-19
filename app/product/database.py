"""Explicit PostgreSQL connections and checksum-verified transactional migrations.

No connection is opened on import. The caller supplies a server-side DSN; it is
never included in logs, public contracts or error messages by this module.
"""

from hashlib import sha256
from ipaddress import ip_address
import os
from pathlib import Path
import re
import time
from typing import Mapping

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row


class MigrationError(RuntimeError):
    pass


class DatabaseConfigurationError(ValueError):
    """Invalid server configuration, with no DSN or credential in the message."""


def _connection_parameters(dsn: str) -> dict[str, str]:
    if not isinstance(dsn, str) or not dsn.strip():
        raise DatabaseConfigurationError("Set TAFFYBOP_DATABASE_URL before database access.")
    try:
        parameters = conninfo_to_dict(dsn)
    except (psycopg.Error, ValueError, TypeError):
        raise DatabaseConfigurationError("The configured database connection string is invalid.") from None
    if parameters.get("service") or any(not parameters.get(key) for key in ("host", "dbname", "user")):
        raise DatabaseConfigurationError("Use an explicit database host, database and user without service indirection.")
    if "," in parameters["host"] or "," in parameters.get("hostaddr", ""):
        raise DatabaseConfigurationError("Configure a single database host.")
    return parameters


def _loopback(value: str) -> bool:
    if value.lower() == "localhost":
        return True
    try:
        return ip_address(value).is_loopback
    except ValueError:
        return False


def _neon_parameters(parameters: dict[str, str]) -> tuple[dict[str, str], bool]:
    host = parameters["host"].lower()
    if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+neon\.tech", host):
        raise DatabaseConfigurationError("The Neon backend requires a Neon DNS endpoint.")
    if parameters.get("hostaddr") or not parameters.get("password"):
        raise DatabaseConfigurationError("Use an explicit Neon credential and DNS endpoint without an address override.")
    if parameters.get("sslmode", "verify-full") != "verify-full":
        raise DatabaseConfigurationError("Neon connections require sslmode=verify-full.")
    root = parameters.get("sslrootcert", "system")
    if root == "system":
        if psycopg.pq.version() < 160000:
            raise DatabaseConfigurationError("System CA verification requires libpq 16 or an explicit CA file.")
    else:
        try:
            valid_root = Path(root).is_absolute() and Path(root).is_file() and os.access(root, os.R_OK)
        except (OSError, ValueError):
            valid_root = False
        if not valid_root:
            raise DatabaseConfigurationError("Configure sslrootcert=system or a readable absolute CA file.")
    if parameters.get("gssencmode", "disable") != "disable":
        raise DatabaseConfigurationError("Neon connections must use verified TLS, without GSS transport.")
    # Explicit settings override weaker ambient libpq SSL defaults. libpq validates
    # the actual CA contents and certificate chain when connect() is called.
    return {**parameters, "host": host, "sslmode": "verify-full", "sslrootcert": root,
            "gssencmode": "disable"}, host.split(".", 1)[0].endswith("-pooler")


class Database:
    def __init__(self, dsn: str, *, prepare_threshold: int | None = 5, connect_attempts: int = 1):
        if type(connect_attempts) is not int or not 1 <= connect_attempts <= 3:
            raise DatabaseConfigurationError("Database connection attempts must be between one and three.")
        self._dsn = dsn
        self._prepare_threshold = prepare_threshold
        self._connect_attempts = connect_attempts
        self._migration_allowed = True
        self._validated_configuration = False

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, *, for_migrations: bool = False):
        """Validate explicit local/Neon configuration without opening a connection.

        The migration override selects a direct connection only for administration;
        it never silently replaces the runtime endpoint or starts migrations.
        Direct construction remains available for existing injected local fixtures.
        """
        environment = os.environ if env is None else env
        backend = environment.get("TAFFYBOP_DATABASE_BACKEND", "local")
        if backend not in {"local", "neon"}:
            raise DatabaseConfigurationError("TAFFYBOP_DATABASE_BACKEND must be local or neon.")
        # libpq service files / hostaddr can redirect an otherwise explicit host.
        if any(environment.get(key) or os.environ.get(key) for key in ("PGSERVICE", "PGHOSTADDR")):
            raise DatabaseConfigurationError("Remove ambient libpq service or address overrides.")
        runtime = _connection_parameters(environment.get("TAFFYBOP_DATABASE_URL", ""))
        selected = runtime
        if for_migrations and "TAFFYBOP_MIGRATION_DATABASE_URL" in environment:
            selected = _connection_parameters(environment["TAFFYBOP_MIGRATION_DATABASE_URL"])
        pooled = False
        if backend == "neon":
            # Validate both endpoints: a migration-only invocation must not hide
            # unsafe runtime settings that the application would later use.
            _neon_parameters(runtime)
            selected, pooled = _neon_parameters(selected)
            if for_migrations and pooled:
                raise DatabaseConfigurationError("Neon migrations require a direct endpoint in TAFFYBOP_MIGRATION_DATABASE_URL.")
        else:
            for parameters in (runtime, selected):
                host, address = parameters["host"], parameters.get("hostaddr")
                if not (Path(host).is_absolute() or _loopback(host)) or (address and not _loopback(address)):
                    raise DatabaseConfigurationError("The local backend permits only a Unix socket or loopback host.")
        attempts = environment.get("TAFFYBOP_DATABASE_CONNECT_ATTEMPTS", "1")
        if attempts not in {"1", "2", "3"}:
            raise DatabaseConfigurationError("Database connection attempts must be between one and three.")
        database = cls(make_conninfo(**selected), prepare_threshold=None if pooled else 5,
                       connect_attempts=int(attempts))
        database._migration_allowed = not pooled
        database._validated_configuration = True
        return database

    def connect(self):
        # Short-lived connections close/commit or roll back with the context.
        # A bounded pool belongs with the API/worker process in later stories.
        for attempt in range(self._connect_attempts):
            try:
                return psycopg.connect(self._dsn, row_factory=dict_row, connect_timeout=5,
                                       prepare_threshold=self._prepare_threshold)
            except psycopg.Error as exc:
                # Only connection establishment can repeat. The returned context,
                # SQL, COMMIT and provider requests are never enclosed in retries.
                if isinstance(exc, psycopg.OperationalError) and attempt + 1 < self._connect_attempts:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                if not self._validated_configuration:
                    raise
                # Driver errors can echo configuration; keep them out of logs.
                raise psycopg.OperationalError("The configured database connection could not be established.") from None

    def migrate(self, migrations_dir: Path | None = None) -> tuple[str, ...]:
        if not self._migration_allowed:
            raise DatabaseConfigurationError("Migrations cannot use a pooled Neon connection.")
        directory = migrations_dir or Path(__file__).with_name("migrations")
        files = sorted(directory.glob("[0-9][0-9][0-9]_*.sql"))
        if not files:
            raise MigrationError("No product migrations found")
        applied = []
        with self.connect() as conn:
            # Transaction-scoped lock serializes even the initial schema create.
            conn.execute("SELECT pg_advisory_xact_lock(729041, 102)")
            conn.execute("CREATE SCHEMA IF NOT EXISTS product")
            conn.execute("""CREATE TABLE IF NOT EXISTS product.schema_migrations (
                version text PRIMARY KEY, sha256 text NOT NULL,
                applied_at timestamptz NOT NULL DEFAULT now())""")
            existing = {r["version"]: r["sha256"] for r in conn.execute(
                "SELECT version, sha256 FROM product.schema_migrations"
            )}
            available = {path.name for path in files}
            if existing.keys() - available:
                raise MigrationError("Applied product migration is missing")
            for path in files:
                source = path.read_bytes()
                digest = sha256(source).hexdigest()
                if path.name in existing:
                    if existing[path.name] != digest:
                        raise MigrationError("Applied product migration checksum changed")
                    continue
                if existing and path.name < max(existing):
                    raise MigrationError("Product migrations must be appended in order")
                conn.execute(source.decode("utf-8"), prepare=False)
                conn.execute(
                    "INSERT INTO product.schema_migrations(version, sha256) VALUES (%s, %s)",
                    (path.name, digest),
                )
                applied.append(path.name)
        return tuple(applied)
