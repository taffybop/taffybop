"""Single-role Cloud Run entrypoint. No migration, provisioning or local bootstrap."""
import asyncio
import json
import os
import sys
from hashlib import sha256
from pathlib import Path

import certifi
from psycopg.conninfo import make_conninfo

from app.product.auth import OIDCSettings
from app.product.cloud_run_config import (
    API_SECRETS, WORKER_SECRETS, MAX_CONFIG_BYTES, CloudRunConfig,
    CloudRunConfigurationError, _unique_json, validate_runtime_port,
)
from app.product.cloud_run_http import MetadataAccessToken, create_worker_app
from app.product.cloud_run_secrets import load_secrets
from app.product.cloud_run_state import Deployment, Delivery, verify_schema
from app.product.cloud_tasks import CloudTasksPublisher, CloudTasksTarget
from app.product.control_storage import R2ControlStore, RemoteDeletionLedger, RemoteSubmissionJournal
from app.product.database import Database, _connection_parameters
from app.product.r2_storage import R2ArtifactStore
from app.product.repository import ProductRepository


def runtime_config(role, env):
    try:
        raw = env["TAFFYBOP_CLOUD_CONFIG"]
        if (not isinstance(raw, str) or not 0 < len(raw.encode()) <= MAX_CONFIG_BYTES
                or role not in {"api", "worker"} or (API_SECRETS | WORKER_SECRETS).intersection(env)
                or any(k.startswith("TAFFYBOP_") and k != "TAFFYBOP_CLOUD_CONFIG" for k in env)):
            raise ValueError()
        config = CloudRunConfig.model_validate(json.loads(raw, object_pairs_hook=_unique_json))
        if env["K_SERVICE"] != getattr(config, role).name:
            raise ValueError()
        return config, validate_runtime_port(config, role, env)
    except Exception:
        raise CloudRunConfigurationError("Invalid Cloud Run role or configuration") from None


def _value(secrets, key):
    raw = secrets[key].decode("utf-8")
    if not raw or raw.strip() != raw or any(ord(c) < 32 for c in raw):
        raise CloudRunConfigurationError("Invalid runtime credential")
    return raw


# The initial direct Neon URL pins an absolute certifi path on the source Mac.
# Identify only that path, without embedding the owner's local directory in the image.
_SOURCE_CA_PATH_SHA256 = "2b6eba52d3fffb085eb118342402299e822f88626f4df7df743fc15b02cbd15b"
_SOURCE_CA_BYTES_SHA256 = "9cc2a774b5198dcff14d9be1e66091f538975d867ce029a96bce15a55dfd730f"


def _container_database_url(dsn: str) -> str:
    """Resolve the initial certifi location only when the CA bytes are identical."""
    fields = _connection_parameters(dsn)
    if sha256(fields.get("sslrootcert", "").encode()).hexdigest() != _SOURCE_CA_PATH_SHA256:
        return dsn
    bundle = Path(certifi.where())
    if (fields.get("sslmode") != "verify-full" or not bundle.is_absolute()
            or sha256(bundle.read_bytes()).hexdigest() != _SOURCE_CA_BYTES_SHA256):
        raise CloudRunConfigurationError("Unexpected database trust configuration")
    updated = make_conninfo(dsn, sslrootcert=str(bundle))
    if _connection_parameters(updated) != dict(fields, sslrootcert=str(bundle)):
        raise CloudRunConfigurationError("Database connection fields changed")
    return updated


def _identity(config, secrets):
    return OIDCSettings.from_env({
        "TAFFYBOP_RUNTIME_PROFILE": "disabled", "TAFFYBOP_OIDC_BROKER": "auth0",
        "TAFFYBOP_PUBLIC_ORIGIN": config.api.origin, "TAFFYBOP_OIDC_ISSUER": config.oidc_issuer,
        "TAFFYBOP_OIDC_CLIENT_ID": config.oidc_client_id,
        "TAFFYBOP_OIDC_GOOGLE_CONNECTION": config.oidc_google_connection,
        "TAFFYBOP_OIDC_EMAIL_CONNECTION": config.oidc_email_connection,
        # Legacy settings require paths. The remote factory never opens either
        # one, and the non-root container cannot create children of /dev/null.
        "TAFFYBOP_ARTIFACT_ROOT": "/dev/null/artifacts",
        "TAFFYBOP_DELETION_LEDGER_ROOT": "/dev/null/ledger",
        **{name: _value(secrets, name) for name in (
            "TAFFYBOP_OIDC_CLIENT_SECRET", "TAFFYBOP_SESSION_SECRET", "TAFFYBOP_DATABASE_URL")},
    })


def _resources(config, secrets):
    # Direct Neon endpoint only. Startup never calls migrate().
    database = Database.from_env({
        "TAFFYBOP_DATABASE_BACKEND": "neon", "TAFFYBOP_DATABASE_CONNECT_ATTEMPTS": "3",
        "TAFFYBOP_DATABASE_URL": _value(secrets, "TAFFYBOP_DATABASE_URL"),
    }, for_migrations=True)
    keys = dict(access_key_id=_value(secrets, "TAFFYBOP_R2_ACCESS_KEY_ID"),
                secret_access_key=_value(secrets, "TAFFYBOP_R2_SECRET_ACCESS_KEY"))
    a, c = config.artifacts, config.external_controls
    storage = R2ArtifactStore(**a.model_dump(), **keys)
    controls = R2ControlStore(endpoint_url=c.endpoint_url, bucket=c.bucket, prefix=c.prefix,
        artifact_endpoint_url=a.endpoint_url, artifact_bucket=a.bucket, artifact_prefix=a.prefix, **keys)
    return database, storage, controls


def _application(config, role, secrets, token):
    if role not in ("api", "worker") or set(secrets) != set(getattr(config, role).secrets):
        raise CloudRunConfigurationError("Incorrect role credentials")
    db, storage, controls = _resources(config, secrets)
    deployment = Deployment(db, config)
    c = config.external_controls
    pins = dict(ledger_identity=c.ledger_identity, ready_manifest_sha256=c.ready_manifest_sha256)
    ledger = RemoteDeletionLedger(controls, **pins)
    publisher = CloudTasksPublisher(CloudTasksTarget(config.project_id, config.region, config.queue_name,
        config.worker.origin, config.task_invoker_service_account), token)
    with deployment.guard() as conn:
        verify_schema(conn)
        ledger.require_ready()
        storage.check_ready()
        if role == "api":
            from app.product.cloud_run_api import create_cloud_api
            delivery = Delivery(deployment, publisher)
            return create_cloud_api(config, database=db, storage=storage, ledger=ledger, wake=delivery.wake,
                                    oidc=_identity(config, secrets), guard=deployment.guard)

        from app.product.cloud_run_execution import CloudRunExecution
        repo = ProductRepository(db, storage, deletion_ledger=ledger,
                                 enforce_resource_limits=True, enforce_customer_quotas=True)
        execution = CloudRunExecution(repo, RemoteSubmissionJournal(controls, **pins),
            llama_policy_id=config.llama_policy_id, sarvam_policy_id=config.sarvam_policy_id,
            account_evidence={"llamaparse": secrets["TAFFYBOP_LLAMA_ACCOUNT_EVIDENCE"],
                              "sarvam": secrets["TAFFYBOP_SARVAM_ACCOUNT_EVIDENCE"]},
            environ={key: _value(secrets, key) for key in ("LLAMA_CLOUD_API_KEY", "TAFFYBOP_SARVAM_API_KEY")})
        execution.check()
        delivery = Delivery(deployment, publisher, executor=execution, batch=config.repair_batch_size)
        return create_worker_app(config, process=delivery.process, repair=delivery.repair)


def main(argv=None):
    try:
        role, = sys.argv[1:] if argv is None else argv
        if os.geteuid() != 10001:
            raise CloudRunConfigurationError("Unexpected runtime identity")
        config, port = runtime_config(role, os.environ)
        token = MetadataAccessToken(getattr(config, role).service_account)
        secrets = asyncio.run(load_secrets(config, role, token=token))
        secrets["TAFFYBOP_DATABASE_URL"] = _container_database_url(
            _value(secrets, "TAFFYBOP_DATABASE_URL")).encode()
        app = _application(config, role, secrets, token)
        del secrets
        if role == "api":
            from app.product.cloud_run_api import serve_api
            serve_api(app, config, port)
        else:
            import uvicorn
            uvicorn.run(app, host="0.0.0.0", port=port, proxy_headers=False, server_header=False,
                        access_log=False, log_level="critical", timeout_graceful_shutdown=8, ws="none")
        return 0
    except Exception:
        print("Cloud Run startup failed. Verify identity, configuration and active deployment.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
