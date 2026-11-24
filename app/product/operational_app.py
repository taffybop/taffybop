"""Persistent local app backed by existing Neon, private R2 and standing policies.

Use explicit preparation and migration commands before serving. API and worker
are separate processes; only the worker command reads provider credentials.
"""
from __future__ import annotations

import argparse
import asyncio
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
from typing import Literal
from uuid import UUID

from dotenv import dotenv_values
from pydantic import Field
from psycopg.conninfo import conninfo_to_dict

from app.product import hosted_development as hosted
from app.product.contracts import Contract
from app.product.database import Database
from app.product.hosted_qualification import read_completed_qualification
from app.product.operational_runtime import OperationalRuntime
from app.product.operational_worker import OperationalWorkerConfig


class OperationalAppConfig(Contract):
    connection_mode: Literal["pooled", "direct"] = "pooled"
    env_file: Path
    env_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    qualification_file: Path
    qualification_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    schema_extensions: dict[str, str]
    llama_policy_id: UUID
    sarvam_policy_id: UUID
    account_evidence_paths: dict[str, Path]
    wake_path: Path


def load_config(path):
    config = OperationalAppConfig.model_validate_json(hosted._private_bytes(path))
    if (sha256(hosted._private_bytes(config.env_file)).hexdigest() != config.env_sha256
            or sha256(hosted._private_bytes(config.qualification_file)).hexdigest() != config.qualification_sha256):
        raise ValueError("The exact hosted configuration or qualification changed")
    values = hosted.load_configuration(config.env_file)
    read_completed_qualification(config.qualification_file, values, schema_extensions=config.schema_extensions)
    worker_config(config)  # Validate the same absolute/private notification/evidence paths.
    if config.connection_mode == "direct":
        values = direct_configuration(values)
    return config, {**values, "TAFFYBOP_DATABASE_CONNECT_ATTEMPTS": "3"}


def direct_configuration(values):
    """Select the qualified endpoint's direct connection without altering evidence."""
    try:
        pooled = conninfo_to_dict(values["TAFFYBOP_DATABASE_URL"])
        direct = conninfo_to_dict(values["TAFFYBOP_MIGRATION_DATABASE_URL"])
        first, separator, domain = pooled["host"].lower().partition(".")
        if (not separator or not first.endswith("-pooler")
                or direct["host"].lower() != first.removesuffix("-pooler") + "." + domain
                or any(not pooled.get(name) or pooled[name] != direct.get(name)
                       for name in ("dbname", "user", "password"))
                or pooled.get("port", "5432") != direct.get("port", "5432")
                or any(dsn.get("sslmode", "verify-full") != "verify-full" for dsn in (pooled, direct))
                or pooled.get("sslrootcert", "system") != direct.get("sslrootcert", "system")):
            raise ValueError()
        selected = {**values, "TAFFYBOP_DATABASE_URL": values["TAFFYBOP_MIGRATION_DATABASE_URL"]}
        Database.from_env(selected)  # Revalidate Neon TLS and address overrides offline.
        return selected
    except Exception:
        raise ValueError("Direct mode must use the same qualified Neon database and credentials with verified TLS") from None


def worker_config(config):
    return OperationalWorkerConfig(llama_policy_id=config.llama_policy_id, sarvam_policy_id=config.sarvam_policy_id,
        account_evidence_paths=config.account_evidence_paths, wake_path=config.wake_path, recovery_seconds=3600)


def runtime(config, values):
    return OperationalRuntime(Database.from_env(values), llama_policy_id=config.llama_policy_id,
                              sarvam_policy_id=config.sarvam_policy_id, wake_path=config.wake_path)


def create_application(config, values):
    hosted.install_environment(values)
    from app.product.server import create_product_app
    application = create_product_app()
    application.state.product_operational_runtime = runtime(config, values)
    return application


def read_keys(path):
    values = dotenv_values(stream=StringIO(hosted._private_bytes(path).decode()), interpolate=False)
    if (set(values) != {"LLAMA_CLOUD_API_KEY", "TAFFYBOP_SARVAM_API_KEY"}
            or any(not isinstance(value, str) or not value or len(value) > 4096
                   or any(ord(char) < 33 or ord(char) > 126 for char in value) for value in values.values())):
        raise ValueError("Use the existing dedicated provider credential file")
    return values


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "prepare", "serve", "worker"))
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--keys", type=Path)
    args = parser.parse_args()
    try:
        config, values = load_config(args.config)
        control = runtime(config, values)
        if args.command == "prepare":
            result = {"verified_workspaces_prepared": control.prepare_existing_owners(), "provider_calls": 0}
        elif args.command == "check":
            result = {"llamaparse": control.policy_status("llamaparse"), "sarvam": control.policy_status("sarvam"),
                      "provider_calls": 0, "credentials_read": False}
        elif args.command == "serve":
            gate = hosted._tls_gate()
            cert, key, deadline = gate.check_tls()
            application = create_application(config, values)
            asyncio.run(hosted._run_server(gate.DeadlineBoundary(application, deadline), cert, key, deadline))
            return
        else:
            if args.keys is None:
                raise ValueError("The worker requires an explicit private credential path")
            credentials = read_keys(args.keys)
            hosted.install_environment(values)
            os.environ.update(credentials)
            os.environ["TAFFYBOP_RUNTIME_PROFILE"] = "product_worker_local"
            from app.product.operational_worker import OperationalWorker
            worker = OperationalWorker(Database.from_env(values), Path(values["TAFFYBOP_ARTIFACT_ROOT"]),
                Path(values["TAFFYBOP_DELETION_LEDGER_ROOT"]), worker_config(config), environ=dict(os.environ))
            # watch validates before scanning and can recover a transient
            # connection failure without bypassing configuration checks.
            asyncio.run(worker.watch())
            return
        print(json.dumps(result, default=str))
    except Exception as exc:
        # Connection/provider text may contain credentials; fixed class only.
        parser.exit(1, "Operational app unavailable; inspect safe diagnostics (" + type(exc).__name__ + ").\n")


if __name__ == "__main__":
    main()
