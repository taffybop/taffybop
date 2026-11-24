"""Explicit local API launcher for a separately qualified Neon/R2 workspace.

This does not provision resources, migrate a database, grant allowances, copy
customer data, or run a provider worker. The historical pilot launcher remains
unchanged. Credentials are read only from an explicit owner-private env file.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
from hashlib import sha256
import importlib
import importlib.util
from io import StringIO
import json
import os
from pathlib import Path
import stat
import sys
from typing import Mapping

from dotenv import dotenv_values
from psycopg.conninfo import conninfo_to_dict

from app.product.auth import OIDCSettings
from app.product.database import Database
from app.product.storage_configuration import create_artifact_store


ROOT = Path(__file__).resolve().parents[2]
TLS_GATE = ROOT / "tmp/user-testing-local-https-20261119/gate.py"
TLS_GATE_SHA256 = "7110b12599fc31414a681193e80cc1e41dee2794271a03d4a03cc865c79d4e02"
ORIGIN = "https://localhost:8046"
FIXED = {
    "TAFFYBOP_PRODUCT_MODE": "oidc",
    "TAFFYBOP_RUNTIME_PROFILE": "disabled",
    "TAFFYBOP_DEPLOYMENT": "local",
    "TAFFYBOP_PUBLIC_ORIGIN": ORIGIN,
    "TAFFYBOP_OIDC_ISSUER": "https://dev-8nu8gk8qaeu6cgug.jp.auth0.com/",
    "TAFFYBOP_OIDC_CLIENT_ID": "zH8jOEtIRWpXSlCVPr3DNtqq0MJJsTC9",
    "TAFFYBOP_OIDC_BROKER": "auth0",
    "TAFFYBOP_OIDC_GOOGLE_CONNECTION": "google-oauth2",
    "TAFFYBOP_OIDC_EMAIL_CONNECTION": "Username-Password-Authentication",
    "TAFFYBOP_DATABASE_BACKEND": "neon",
    "TAFFYBOP_ARTIFACT_BACKEND": "r2",
    "TAFFYBOP_EXTRACTION_ENABLED": "false",
    "TAFFYBOP_EXTRACTION_LIVE_QUALIFIED": "false",
    "PARSER_LATENCY_PREWARM_ENABLED": "false",
    "PARSER_UI_DIST_PATH": str(ROOT / "frontend/dist-static"),
}
VARIABLE_KEYS = {
    "TAFFYBOP_OIDC_CLIENT_SECRET", "TAFFYBOP_SESSION_SECRET",
    "TAFFYBOP_DATABASE_URL", "TAFFYBOP_MIGRATION_DATABASE_URL",
    "TAFFYBOP_ARTIFACT_ROOT", "TAFFYBOP_DELETION_LEDGER_ROOT",
    "TAFFYBOP_R2_ENDPOINT_URL", "TAFFYBOP_R2_BUCKET", "TAFFYBOP_R2_PREFIX",
    "TAFFYBOP_R2_ACCESS_KEY_ID", "TAFFYBOP_R2_SECRET_ACCESS_KEY",
}
HOSTED_MARKERS = (
    "RENDER", "RENDER_SERVICE_ID", "DYNO", "K_SERVICE",
    "AWS_LAMBDA_FUNCTION_NAME", "WEBSITE_INSTANCE_ID", "CF_PAGES",
)
PROVIDER_KEYS = {"GOOGLE_API_KEY", "GEMINI_API_KEY", "SARVAM_API_KEY"}


class HostedDevelopmentError(RuntimeError):
    """A fixed public-safe error without credentials or driver details."""


def _private_bytes(path: Path) -> bytes:
    if not path.is_absolute():
        raise HostedDevelopmentError("Use an absolute owner-private file path.")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_uid != os.getuid() or not 0 < info.st_size <= 65536):
                raise ValueError()
            return stream.read(65537)
    except (OSError, ValueError):
        raise HostedDevelopmentError("Required private configuration is missing or unsafe.") from None


def load_configuration(path: Path) -> dict[str, str]:
    """Offline validation only: no network call, import-time API or file write."""
    if any(os.environ.get(name) for name in HOSTED_MARKERS):
        raise HostedDevelopmentError("This launcher is restricted to the local development host.")
    try:
        values = dotenv_values(stream=StringIO(_private_bytes(path).decode("utf-8")), interpolate=False)
        if (set(values) != set(FIXED) | VARIABLE_KEYS
                or any(not isinstance(value, str) or not value for value in values.values())
                or any(values.get(name) != value for name, value in FIXED.items())):
            raise ValueError()
        settings = OIDCSettings.from_env(values)
        # The hosted workspace must have a distinct ledger, never a pilot ledger.
        ledger = settings.deletion_ledger_root.resolve()
        historical_roots = (
            ROOT / "tmp/user-testing-20261119", ROOT / "tmp/sarvam-document-flow-20261117",
            ROOT / "tmp/signedin-document-flow-20261117", ROOT / "tmp/signedin-readonly-followup-20261117",
        )
        if any(ledger.is_relative_to(base.resolve()) for base in historical_roots):
            raise ValueError()
        Database.from_env(values)
        Database.from_env(values, for_migrations=True)
        runtime = conninfo_to_dict(values["TAFFYBOP_DATABASE_URL"])
        migration = conninfo_to_dict(values["TAFFYBOP_MIGRATION_DATABASE_URL"])
        runtime_host = runtime["host"].lower().split(".")
        runtime_host[0] = runtime_host[0].removesuffix("-pooler")
        if (".".join(runtime_host) != migration["host"].lower()
                or runtime["dbname"] != migration["dbname"]):
            raise ValueError()
        # Construction verifies explicit SDK settings but issues no object request.
        create_artifact_store(settings.artifact_root, environ=values)
        return dict(values)
    except Exception:
        raise HostedDevelopmentError("Hosted development configuration is invalid.") from None


def require_qualification(path: Path, values: Mapping[str, str]) -> None:
    """Require completed real qualification for exactly this target, offline."""
    try:
        from app.product.hosted_qualification import read_completed_qualification
        read_completed_qualification(path, values)
    except Exception:
        raise HostedDevelopmentError("Completed live qualification for this exact workspace is required.") from None


def _tls_gate():
    try:
        if sha256(_private_bytes(TLS_GATE)).hexdigest() != TLS_GATE_SHA256:
            raise ValueError()
        spec = importlib.util.spec_from_file_location("taffybop_hosted_development_tls_gate", TLS_GATE)
        if spec is None or spec.loader is None:
            raise ValueError()
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception:
        raise HostedDevelopmentError("The existing approved localhost TLS gate is unavailable or changed.") from None


def install_environment(values: Mapping[str, str]) -> None:
    """Replace inherited product/provider settings inside this new process only."""
    for name in list(os.environ):
        if (name.startswith(("TAFFYBOP_", "PARSER_", "LLAMA_", "AWS_", "PG"))
                or name in PROVIDER_KEYS):
            os.environ.pop(name, None)
    os.environ.update(values)


def _product_app():
    # Import only after private settings are installed; server creates one app.
    if "app.product.server" in sys.modules:
        raise HostedDevelopmentError("Start hosted development in a fresh process.")
    return importlib.import_module("app.product.server").app


async def _run_server(application, cert: Path, key: Path, deadline: datetime) -> None:
    import uvicorn
    server = uvicorn.Server(uvicorn.Config(
        application, host="127.0.0.1", port=8046, workers=1, proxy_headers=False,
        access_log=False, log_level="critical", ssl_certfile=str(cert), ssl_keyfile=str(key),
    ))
    running = asyncio.create_task(server.serve())
    timer = asyncio.create_task(asyncio.sleep(max(0, (deadline - datetime.now(timezone.utc)).total_seconds())))
    try:
        await asyncio.wait((running, timer), return_when=asyncio.FIRST_COMPLETED)
    finally:
        server.should_exit = True
        timer.cancel()
        await running


def serve(env_file: Path, qualification: Path) -> None:
    values = load_configuration(env_file)
    require_qualification(qualification, values)
    gate = _tls_gate()
    cert, key, deadline = gate.check_tls()
    install_environment(values)
    app = _product_app()
    service = app.state.product_api_service
    if (service is None or service.parse_admission is not None
            or app.state.product_extraction_admission is not None):
        raise HostedDevelopmentError("Provider admission must remain disabled.")
    asyncio.run(_run_server(gate.DeadlineBoundary(app, deadline), cert, key, deadline))


def main() -> None:
    parser = argparse.ArgumentParser(description="Local HTTPS product API using qualified hosted development storage")
    parser.add_argument("command", choices=("check", "serve"))
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--qualification", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "check":
            values = load_configuration(args.env_file)
            if args.qualification is not None:
                require_qualification(args.qualification, values)
            print(json.dumps({"configuration_valid": True, "offline_only": True,
                              "qualification_verified": args.qualification is not None,
                              "provider_execution_enabled": False}))
        else:
            if args.qualification is None:
                raise HostedDevelopmentError("Provide completed live qualification before starting the API.")
            serve(args.env_file, args.qualification)
    except Exception:
        parser.exit(1, "Hosted development did not complete; inspect private setup and qualification evidence.\n")


if __name__ == "__main__":
    main()
