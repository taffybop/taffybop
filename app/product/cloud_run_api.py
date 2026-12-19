"""Public Cloud Run role. No ambient app, POSIX state or provider credentials."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractContextManager
import logging
import os
import sys
from urllib.parse import urlsplit

from fastapi import FastAPI
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response
import uvicorn

from app.llamaparse_api import MAX_BODY_BYTES
from app.product.api import ProductAPIService, mount_product_routes
from app.product.application import build_product_app
from app.product.auth import IdentityRepository, OIDCSettings, SessionIdentity
from app.product.cloud_run_config import CloudRunConfig, CloudRunConfigurationError
from app.product.control_storage import R2ControlStore, RemoteDeletionLedger
from app.product.database import Database
from app.product.hosted_staging import HostedRuntime
from app.product.provider_config import load_provider_configuration
from app.product.r2_storage import R2ArtifactStore
from app.product.repository import ProductRepository


class CloudRuntime(HostedRuntime):
    """Keep hosted policy checks and verified-only onboarding without a wake file."""

    def __init__(self, database: Database, config: CloudRunConfig, wake: Callable[[], None]):
        self.database = database
        self.policy_ids = {"llamaparse": config.llama_policy_id, "sarvam": config.sarvam_policy_id}
        self._wake = wake

    def wake(self):
        # Admission and its notification have already committed atomically. The
        # scheduled relay recovers an unconfirmed wake without re-admitting work.
        try:
            self._wake()
        except Exception:
            logging.getLogger(__name__).warning("Cloud task notification deferred")


_HEADERS = frozenset({
    b"cookie", b"authorization", b"origin", b"sec-fetch-site", b"sec-fetch-mode",
    b"content-type", b"content-length", b"accept", b"range", b"if-none-match",
    b"if-modified-since", b"idempotency-key",
})


_APP_ORIGIN = "https://app.taffybop.io"
_MANAGED_HOST = b"taffybop-api-1061605672294.asia-south1.run.app"


class CloudIngress:
    """Single managed TLS origin. Never trust caller-supplied proxy metadata."""

    def __init__(self, app, *, origin: str, guard: Callable[[], AbstractContextManager]):
        self.app = app
        self.hostname = urlsplit(origin).hostname
        self.host = self.hostname.encode("ascii")
        # Cloudflare connects to the managed TLS endpoint. Only the reviewed
        # public origin determines the internal Host, OAuth redirects and CSRF.
        self.transport_host = _MANAGED_HOST if origin == _APP_ORIGIN else self.host
        self.guard = guard

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def reject(status):
            await Response(status_code=status, headers={"Cache-Control": "no-store"})(scope, receive, send)

        headers = [(name.lower(), value) for name, value in scope["headers"]]
        hosts = [value for name, value in headers if name == b"host"]
        if hosts not in ([self.transport_host], [self.transport_host + b":443"]):
            return await reject(421)
        if self.transport_host != self.host and scope["path"] != "/readyz":
            # Routing hint only, never authentication. A visitor following an
            # old bookmark should start a fresh session on the canonical host.
            # Never redirect a callback, credentials, query string or body.
            hint = [v for k, v in headers if k == b"x-taffybop-route"]
            if hint != [self.host]:
                if (not hint and scope["method"] in ("GET", "HEAD")
                        and scope["path"] in ("/", "/sign-in", "/sign-up", "/documents", "/extract", "/account")):
                    await Response(status_code=302, headers={
                        "Location": _APP_ORIGIN + scope["path"],
                        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                    })(scope, receive, send)
                    return
                return await reject(421)
        lengths = [value for name, value in headers if name == b"content-length"]
        if lengths and (len(lengths) != 1 or len(lengths[0]) > 20 or not lengths[0].isdigit()
                        or any(name == b"transfer-encoding" for name, _ in headers)):
            return await reject(400)
        length = int(lengths[0]) if lengths else 0
        if length > MAX_BODY_BYTES:
            return await reject(413)
        # ProductBoundaryMiddleware authenticates /v2 before it bounds both
        # declared and streaming input. All other routes are strictly bodyless.
        if not scope["path"].startswith("/v2/") or scope["method"] in {"GET", "HEAD", "OPTIONS"}:
            if length:
                return await reject(413)
            try:
                async with asyncio.timeout(5):
                    while True:
                        message = await receive()
                        if message["type"] == "http.disconnect":
                            return
                        if message.get("body"):
                            return await reject(413)
                        if not message.get("more_body", False):
                            break
            except TimeoutError:
                return await reject(408)

        # The client remains the immediate managed peer, never X-Forwarded-For.
        filtered = [(name, value) for name, value in headers if name in _HEADERS]
        public = {**scope, "scheme": "https", "server": (self.hostname, 443),
                  "headers": [(b"host", self.host), *filtered]}
        if scope["path"].partition("/")[2].partition("/")[0] not in {"v2", "auth", "readyz"}:
            return await self.app(public, receive, send)

        # Hold the shared database fence for the complete protected request.
        # Responses, including downloads, are already finite byte strings. Keep
        # references until the final ownership check succeeds. Never send even
        # the Set-Cookie headers if the deployment lock was lost mid-request.
        response = []

        async def hold(message):
            if len(response) >= 2 or message.get("more_body"):
                raise RuntimeError("Protected routes require a finite response")
            response.append(message)

        try:
            lease = self.guard()
            await run_in_threadpool(lease.__enter__)
        except Exception:
            return await reject(503)
        try:
            await self.app(public, receive, hold)
        except BaseException:
            await asyncio.shield(run_in_threadpool(lease.__exit__, *sys.exc_info()))
            raise
        try:
            await asyncio.shield(run_in_threadpool(lease.__exit__, None, None, None))
        except Exception:
            return await reject(503)
        for message in response:
            await send(message)


def create_cloud_api(config: CloudRunConfig, *, database: Database, ledger: RemoteDeletionLedger,
                     storage: R2ArtifactStore, wake: Callable[[], None], oidc: OIDCSettings,
                     guard: Callable[[], AbstractContextManager]) -> FastAPI:
    """Assemble only after the launcher verifies the full staged migration inventory."""
    config = CloudRunConfig.model_validate(config.model_dump())
    controls, artifacts = config.external_controls, config.artifacts
    if (not isinstance(ledger, RemoteDeletionLedger) or not isinstance(ledger.store, R2ControlStore)
            or ledger.identity != controls.ledger_identity
            or ledger.ready_manifest_sha256 != controls.ready_manifest_sha256
            or ledger.store.namespace != controls.model_dump(include={"endpoint_url", "bucket", "prefix"})
            or not isinstance(storage, R2ArtifactStore)
            or (storage.endpoint_url, storage.bucket, storage.prefix) !=
               (artifacts.endpoint_url, artifacts.bucket, artifacts.prefix)):
        raise CloudRunConfigurationError("Cloud storage must match the reviewed namespaces and ready marker")
    if (not isinstance(oidc, OIDCSettings) or oidc.origin != config.api.origin or oidc.broker != "auth0"
            or oidc.issuer != config.oidc_issuer or oidc.client_id != config.oidc_client_id
            or oidc.google_connection != config.oidc_google_connection
            or oidc.email_connection != config.oidc_email_connection
            or not oidc.client_secret or len(oidc.session_secret) < 32 or not callable(wake) or not callable(guard)):
        raise CloudRunConfigurationError("Cloud API identity or notification settings are invalid")

    # Never allow construction to bootstrap a binding on a restored or empty DB.
    with database.connect() as connection:
        connection.execute("SET TRANSACTION READ ONLY")
        connection.execute("SET LOCAL statement_timeout = '5s'")
        row = connection.execute("SELECT ledger_id FROM product.deletion_ledger_binding WHERE singleton").fetchone()
        if not row or row["ledger_id"] != ledger.identity:
            raise CloudRunConfigurationError("Missing or mismatched original deletion ledger")

    repository = ProductRepository(database, storage, enforce_customer_quotas=True,
        enforce_resource_limits=True, deletion_ledger=ledger)

    def configure(application):
        application.state.product_api_service = ProductAPIService(
            SessionIdentity(IdentityRepository(database), oidc.origin), repository, load_provider_configuration({}))
        application.state.product_extraction_admission = None
        application.state.product_operational_runtime = CloudRuntime(database, config, wake)
        mount_product_routes(application, oidc=oidc, database=database)

    application = build_product_app(configure, public_docs=False)
    application.add_middleware(CloudIngress, origin=config.api.origin, guard=guard)
    return application


def serve_api(application: FastAPI, config: CloudRunConfig, port: int) -> None:
    if (os.geteuid() == 0 or type(port) is not int or port != config.api.port
            or application.state.oidc_settings.origin != config.api.origin):
        raise CloudRunConfigurationError("Invalid public listener configuration")
    # No access logs containing OAuth codes, document IDs or user query data.
    uvicorn.run(application, host="0.0.0.0", port=port, proxy_headers=False, server_header=False,
                access_log=False, log_level="critical", timeout_graceful_shutdown=8, ws="none")
