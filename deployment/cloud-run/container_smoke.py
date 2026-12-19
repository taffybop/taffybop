"""Build-only smoke. Synthetic dependencies, no service access or local boot."""

from contextlib import nullcontext
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import sys
from uuid import UUID

from starlette.testclient import TestClient

from app.product.auth import OIDCSettings
from app.product.cloud_run_api import create_cloud_api
from app.product.cloud_run_config import API_SECRETS, WORKER_SECRETS, CloudRunConfig
from app.product.cloud_run_http import create_worker_app
from app.product.control_storage import prepare_control_import, R2ControlStore, RemoteDeletionLedger
from app.product.r2_storage import R2ArtifactStore


class ReadOnlyFixture:
    """Only the original binding, pinned empty inventory and bucket check exist."""
    identity = UUID("11111111-1111-4111-8111-111111111111")
    documents = {"bucket": "synthetic-objects", "prefix": "documents/v1",
                 "endpoint_url": "https://" + "a" * 32 + ".r2.cloudflarestorage.com"}
    controls = {**documents, "prefix": "controls/v1"}

    def __init__(self):
        data = {"ledger_id": str(self.identity), "records": []}
        digest = sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.prepared = prepare_control_import(
            namespace=self.controls, receipts={}, source_handover_sha256="b" * 64,
            ledger_manifest=json.dumps(dict(data, version=1, sha256=digest)).encode())

    def connect(self):
        return nullcontext(self)

    def execute(self, sql):
        assert sql.startswith(("SET TRANSACTION READ ONLY", "SET LOCAL statement_timeout",
                               "SELECT ledger_id FROM product.deletion_ledger_binding"))
        return self

    def fetchone(self):
        return {"ledger_id": self.identity}

    def head_bucket(self, *, Bucket):
        assert Bucket == self.documents["bucket"]

    def get_object(self, *, Bucket, Key):
        assert Bucket == self.controls["bucket"] and Key == "controls/v1/ready.json"
        data = self.prepared.ready_bytes
        return {"Body": BytesIO(data), "ContentLength": len(data)}


def synthetic_config(fixture):
    project = "taffybop-smoke"
    def account(role):
        return f"smoke-{role}@{project}.iam.gserviceaccount.com"

    def service(role, names):
        return {"name": f"smoke-{role}", "origin": f"https://smoke-{role}.asia-south1.run.app",
                "service_account": account(role),
                "secrets": {k: f"projects/{project}/secrets/{k.lower()}/versions/1" for k in names}}

    api = service("api", API_SECRETS)
    return CloudRunConfig.model_validate({
        "version": 1, "runtime_contract": "cloud-run-split-v1", "project_id": project,
        "image": f"asia-south1-docker.pkg.dev/{project}/images/product@sha256:" + "c" * 64,
        "api": api, "worker": service("worker", WORKER_SECRETS), "queue_name": "smoke-tasks",
        "task_invoker_service_account": account("tasks"), "scheduler_service_account": account("repair"),
        "oidc_issuer": "https://smoke-issuer.jp.auth0.com/", "oidc_client_id": "synthetic-client",
        "oidc_google_connection": "google-oauth2", "oidc_email_connection": "Username-Password-Authentication",
        "callback_urls": [api["origin"] + "/auth/callback"], "logout_urls": [api["origin"] + "/"],
        "artifacts": fixture.documents, "external_controls": {
            **fixture.controls, "backend": "r2", "ledger_identity": fixture.identity,
            "ready_manifest_sha256": fixture.prepared.ready_manifest_sha256},
        "llama_policy_id": UUID(int=2), "sarvam_policy_id": UUID(int=3),
    })


def synthetic_dependencies(config, fixture):
    credentials = dict(access_key_id="synthetic-id", secret_access_key="synthetic-secret", client=fixture)
    store = R2ControlStore(**fixture.controls, artifact_bucket=fixture.documents["bucket"],
                           artifact_prefix=fixture.documents["prefix"], **credentials)
    ledger = RemoteDeletionLedger(store, ledger_identity=fixture.identity,
                                  ready_manifest_sha256=fixture.prepared.ready_manifest_sha256)
    oidc = OIDCSettings(config.api.origin, config.oidc_issuer, config.oidc_client_id, "synthetic-secret",
                        "x" * 40, "unused", Path("/unused-docs"), Path("/unused-controls"),
                        "auth0", config.oidc_google_connection, config.oidc_email_connection)
    return dict(database=fixture, ledger=ledger, storage=R2ArtifactStore(**fixture.documents, **credentials),
                wake=forbidden, guard=nullcontext, oidc=oidc)


def forbidden(*args):
    raise AssertionError("No dispatch during build")


def smoke():
    fixture = ReadOnlyFixture()
    config = synthetic_config(fixture)
    api = create_cloud_api(config, **synthetic_dependencies(config, fixture))
    worker = create_worker_app(config, process=forbidden, repair=forbidden)

    with TestClient(api, base_url=config.api.origin, follow_redirects=False) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 200
        assert client.get("/healthz", headers={"Host": "untrusted.invalid"}).status_code == 421
        assert client.get("/auth/config").json()["mode"] == "oidc"
        assert client.get("/v2/account").status_code == 401
        assert client.post("/v2/extractions", headers={"Origin": config.api.origin}).status_code == 401
        assert client.post("/tasks/process").status_code == 404
        assert client.get("/openapi.json").status_code == 404
        for page in ("/", "/documents", "/templates", "/extract", "/sign-in", "/sign-up", "/account", "/usage"):
            response = client.get(page)
            assert response.status_code == 200 and "<title>TaffyBop" in response.text, page
        assets = re.findall(r'"/assets/[^"]+\.(?:css|js)"', response.text)
        assert any(asset.endswith('.js"') for asset in assets)
        assert all(client.get(asset.strip('"')).status_code == 200 for asset in assets)

    with TestClient(worker, base_url=config.worker.origin) as client:
        assert client.get("/healthz").status_code == 200
        for task in ("/tasks/process", "/tasks/relay"):
            assert client.post(task).status_code == 401
        for path in ("/", "/documents", "/v2/account", "/auth/login", "/openapi.json"):
            assert client.get(path).status_code == 404


if __name__ == "__main__":
    from app.product import cloud_run_launcher, cloud_run_execution
    from PIL import Image
    import pypdfium2

    if os.getuid() != 10001 or os.getgid() != 10001 or not __debug__:
        raise AssertionError("Smoke must run under the final unprivileged identity with checks enabled")
    assert hasattr(cloud_run_launcher, "main") and cloud_run_execution.CloudRunExecution
    assert pypdfium2.PdfDocument and Image.new("RGB", (1, 1)).size == (1, 1)
    assert json.loads(Path("public/static-api-config.json").read_text())["deploymentMode"] == "api"
    assert len(list(Path("app/product/migrations").glob("*.sql"))) == 27
    assert len(list(Path("deployment/cloud-run/migrations").glob("*.sql"))) == 2
    smoke()
    assert not {"app.product.server", "app.main", "torch", "docling", "transformers"} & sys.modules.keys()
    print("Cloud Run API, worker and compiled UI smoke passed offline")
