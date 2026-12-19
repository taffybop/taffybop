"""Validate a Cloud Run split-service proposal without contacting any service.

This is a review-plan generator, not a launcher or provisioning tool. In particular,
it must never turn the filesystem-based hosted bootstrap into an ephemeral boot.
"""

from __future__ import annotations

import argparse
from hashlib import sha256
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import sys
from collections.abc import Mapping
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


REGION = "asia-south1"
PROJECT = r"[a-z][a-z0-9-]{4,28}[a-z0-9]"
NAME = r"[a-z](?:[a-z0-9-]{0,47}[a-z0-9])?"
SHA256 = r"^[0-9a-f]{64}$"
MAX_CONFIG_BYTES = 65_536
SHARED_SECRETS = frozenset({
    "TAFFYBOP_DATABASE_URL", "TAFFYBOP_R2_ACCESS_KEY_ID", "TAFFYBOP_R2_SECRET_ACCESS_KEY",
})
API_SECRETS = SHARED_SECRETS | {
    "TAFFYBOP_OIDC_CLIENT_SECRET", "TAFFYBOP_SESSION_SECRET",
}
WORKER_SECRETS = SHARED_SECRETS | {
    "LLAMA_CLOUD_API_KEY", "TAFFYBOP_SARVAM_API_KEY",
    "TAFFYBOP_LLAMA_ACCOUNT_EVIDENCE", "TAFFYBOP_SARVAM_ACCOUNT_EVIDENCE",
}
BLOCKERS = (
    "Qualify conditional writes, pagination and receipt recovery in the intended private R2 namespace.",
    "Verify authenticated worker invocation and rejection of both incorrect route identities on managed ingress.",
    "Exercise lost delivery and duplicate continuation recovery with the real queue and scheduler.",
    "Build and inspect the exact Linux image digest and verify its role-specific startup contract.",
    "Verify the exact project, service URLs, secret versions, IAM bindings and Auth0 callbacks before apply.",
    "Complete a stopped-source transfer and qualify the pinned external-control ready manifest.",
    "Validate hosted login, isolation, full processing, interruption recovery and restart before promotion.",
)


class CloudRunConfigurationError(ValueError):
    """A bounded, non-secret public diagnostic."""


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def exact_https_origin(value: str) -> str:
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.port is not None
            or parsed.path or parsed.query or parsed.fragment or not parsed.hostname
            or value != "https://" + parsed.hostname or len(parsed.hostname) > 253
            or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+", parsed.hostname)
            or parsed.hostname in {"example.com", "example.org", "example.net"}
            or parsed.hostname.endswith((".localhost", ".local", ".test", ".example", ".invalid"))):
        raise ValueError("Use an exact non-placeholder HTTPS origin without a path or port")
    try:
        ipaddress.ip_address(parsed.hostname)
    except ValueError:
        return value
    raise ValueError("Use a DNS origin, not an IP address")


class R2Location(StrictModel):
    endpoint_url: str
    bucket: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")
    prefix: str

    @model_validator(mode="after")
    def location(self):
        if not re.fullmatch(r"https://[0-9a-f]{32}\.r2\.cloudflarestorage\.com", self.endpoint_url):
            raise ValueError("Use the exact R2 account endpoint")
        if (not 1 <= len(self.prefix) <= 240
                or not re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", self.prefix)):
            raise ValueError("Use a nonempty R2 prefix with ordinary path segments")
        return self


class ExternalControlBinding(R2Location):
    backend: Literal["r2"]
    ledger_identity: UUID
    ready_manifest_sha256: str = Field(pattern=SHA256)

    @model_validator(mode="after")
    def preserved_identity(self):
        if self.ledger_identity.int == 0 or self.ready_manifest_sha256 == "0" * 64:
            raise ValueError("Pin the existing ledger identity and reviewed ready manifest")
        return self


class ServiceProposal(StrictModel):
    name: str = Field(pattern="^" + NAME + "$")
    origin: str
    service_account: str
    secrets: dict[str, str]
    min_instances: Literal[0] = 0
    max_instances: int = Field(default=1, ge=1, le=2, strict=True)
    concurrency: int = Field(default=1, ge=1, le=8, strict=True)
    memory: Literal["512Mi", "1Gi"] = "512Mi"
    cpu: Literal[1] = 1
    port: int = Field(default=8080, ge=1024, le=65535, strict=True)

    @model_validator(mode="before")
    @classmethod
    def integer_literals(cls, value):
        if isinstance(value, dict) and any(key in value and type(value[key]) is not int for key in ("min_instances", "cpu")):
            raise ValueError("Scaling and CPU literals must be integers")
        return value

    @model_validator(mode="after")
    def boundary(self):
        exact_https_origin(self.origin)
        if self.port == 8081:
            raise ValueError("The ingress port must not collide with the loopback API port")
        return self


class CloudRunConfig(StrictModel):
    version: Literal[1]
    runtime_contract: Literal["cloud-run-split-v1"]
    project_id: str = Field(pattern="^" + PROJECT + "$")
    region: Literal["asia-south1"] = REGION
    image: str
    api: ServiceProposal
    worker: ServiceProposal
    task_invoker_service_account: str
    scheduler_service_account: str
    repair_schedule_minutes: Literal[5, 10, 15] = 5
    repair_batch_size: int = Field(default=3, ge=1, le=3, strict=True)
    queue_name: str = Field(pattern="^" + NAME + "$")
    oidc_issuer: str
    oidc_client_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,256}$")
    oidc_google_connection: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    oidc_email_connection: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    callback_urls: tuple[str, ...]
    logout_urls: tuple[str, ...]
    artifacts: R2Location
    external_controls: ExternalControlBinding
    llama_policy_id: UUID
    sarvam_policy_id: UUID

    @model_validator(mode="before")
    @classmethod
    def no_filesystem_launch(cls, value):
        # Entrypoints are fixed by the image. Never interpret a user-supplied command.
        # Give the old command a fixed error, without echoing supplied arguments.
        if isinstance(value, dict):
            if "version" in value and type(value["version"]) is not int:
                raise ValueError("Version must be an integer")
            if "repair_schedule_minutes" in value and type(value["repair_schedule_minutes"]) is not int:
                raise ValueError("Repair cadence must be an integer")
            for candidate in (value, value.get("api"), value.get("worker")):
                if isinstance(candidate, dict) and any(key in candidate for key in ("command", "args", "bootstrap", "persistent_root")):
                    raise ValueError("Filesystem bootstrap and command overrides are not part of the Cloud Run contract")
        return value

    @model_validator(mode="after")
    def deployment_boundary(self):
        image = re.fullmatch(
            re.escape(REGION) + r"-docker\.pkg\.dev/" + re.escape(self.project_id)
            + r"/[a-z][a-z0-9-]{0,62}/[a-z0-9][a-z0-9._/-]{0,127}@sha256:([0-9a-f]{64})", self.image)
        if not image or image.group(1) == "0" * 64 or any(part in {".", "..", ""} for part in self.image.split("/")[3:]):
            raise ValueError("Pin an exact regional Artifact Registry image digest in this project")
        accounts = (self.api.service_account, self.worker.service_account, self.task_invoker_service_account,
                    self.scheduler_service_account)
        account_pattern = r"[a-z][a-z0-9-]{4,28}[a-z0-9]@" + re.escape(self.project_id) + r"\.iam\.gserviceaccount\.com"
        if len(set(accounts)) != 4 or any(not re.fullmatch(account_pattern, value) for value in accounts):
            raise ValueError("Use four distinct dedicated service accounts in this project")
        if self.api.name == self.worker.name or self.api.origin == self.worker.origin:
            raise ValueError("API and private worker must be distinct services")
        if not urlsplit(self.worker.origin).hostname.endswith(".run.app"):
            raise ValueError("Pin the worker's exact Cloud Run service URL as its task audience")
        if self.worker.max_instances != 1 or self.worker.concurrency != 1:
            raise ValueError("Initial task-worker instance and concurrency bounds are both one")
        for service, names in ((self.api, API_SECRETS), (self.worker, WORKER_SECRETS)):
            if set(service.secrets) != names:
                raise ValueError("The service secret set must match its exact role")
            for reference in service.secrets.values():
                if not re.fullmatch(r"projects/" + re.escape(self.project_id)
                                    + r"/secrets/[A-Za-z0-9_-]{1,255}/versions/[1-9][0-9]*", reference):
                    raise ValueError("Use numeric pinned Secret Manager versions in this project")
            if len(set(service.secrets.values())) != len(service.secrets):
                raise ValueError("Different secret purposes require distinct references")
        if any(self.api.secrets[name] != self.worker.secrets[name] for name in SHARED_SECRETS):
            raise ValueError("Both roles must bind the same reviewed database and R2 credential versions")
        by_purpose = self.api.secrets | self.worker.secrets
        secret_resources = [reference.rsplit("/versions/", 1)[0] for reference in by_purpose.values()]
        if len(set(secret_resources)) != len(secret_resources):
            raise ValueError("Different secret purposes cannot alias one Secret Manager resource")
        exact_https_origin(self.oidc_issuer.rstrip("/"))
        if self.oidc_google_connection == self.oidc_email_connection:
            raise ValueError("Google and email must use distinct reviewed connections")
        if self.oidc_issuer != self.oidc_issuer.rstrip("/") + "/":
            raise ValueError("Pin the canonical OIDC issuer including its final slash")
        if (self.callback_urls != (self.api.origin + "/auth/callback",)
                or self.logout_urls != (self.api.origin + "/",)):
            raise ValueError("Callbacks and logout must exactly match the public API origin")
        if self.llama_policy_id.int == 0 or self.sarvam_policy_id.int == 0 or self.llama_policy_id == self.sarvam_policy_id:
            raise ValueError("Bind the two existing distinct provider policy identities")
        a, b = self.artifacts, self.external_controls
        if (a.endpoint_url, a.bucket) == (b.endpoint_url, b.bucket):
            if a.prefix == b.prefix or a.prefix.startswith(b.prefix + "/") or b.prefix.startswith(a.prefix + "/"):
                raise ValueError("Document artifacts and recovery controls need disjoint R2 prefixes")
        return self


def review_plan(config: CloudRunConfig) -> dict:
    """Return references and intentions only: never launch, migrate or call APIs."""
    config = CloudRunConfig.model_validate(config.model_dump())
    canonical = json.dumps(config.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()
    services = []
    for role, service in (("api", config.api), ("worker", config.worker)):
        services.append({
            "role": role, "name": service.name, "region": config.region,
            "image": config.image, "service_account": service.service_account,
            "origin": service.origin, "port": service.port,
            "min_instances": service.min_instances, "max_instances": service.max_instances,
            "concurrency": service.concurrency, "cpu": service.cpu, "memory": service.memory,
            "request_timeout_seconds": 120 if role == "api" else 180,
            "allow_unauthenticated": role == "api",
            "ingress": "all" if role == "api" else "internal",
            "secret_version_references": dict(sorted(service.secrets.items())),
            "startup_command": ["python", "-m", "app.product.cloud_run_launcher", role],
            "startup_implemented": True,
            "persistent_filesystem_required": False,
            "normal_uid": 10001, "service_account_keys": False,
            "billing_mode": "request-based", "cpu_idle": True,
        })
    bindings = []
    for service in (config.api, config.worker):
        for reference in sorted(set(service.secrets.values())):
            bindings.append({"principal": service.service_account, "role": "roles/secretmanager.secretAccessor",
                             "resource": reference.rsplit("/versions/", 1)[0]})
    queue = f"projects/{config.project_id}/locations/{config.region}/queues/{config.queue_name}"
    for service in (config.api, config.worker):
        bindings.extend([
            {"principal": service.service_account, "role": "roles/cloudtasks.enqueuer", "resource": queue},
            {"principal": service.service_account, "role": "roles/iam.serviceAccountUser", "resource": config.task_invoker_service_account},
        ])
    for principal in (config.task_invoker_service_account, config.scheduler_service_account):
        bindings.append({"principal": principal, "role": "roles/run.invoker",
                         "resource": f"projects/{config.project_id}/locations/{config.region}/services/{config.worker.name}"})
    return {
        "kind": "TaffyBopCloudRunReviewPlan", "schema_version": 1,
        "deployment_ready": False, "apply_supported": False, "network_calls": 0,
        "config_sha256": sha256(canonical).hexdigest(), "project_id": config.project_id,
        "region": config.region, "services": services,
        "service_accounts": [
            {"role": role, "email": email, "user_managed_keys": False}
            for role, email in (("api", config.api.service_account), ("worker", config.worker.service_account),
                                ("task_delivery", config.task_invoker_service_account),
                                ("scheduled_repair", config.scheduler_service_account))
        ],
        "task_queue": {"name": queue, "max_concurrent_dispatches": 1,
                       "max_dispatches_per_second": 1, "max_attempts": 3,
                       "max_retry_seconds": 600, "dispatch_deadline_seconds": 180,
                       "target_origin": config.worker.origin,
                       "target_url": config.worker.origin + "/tasks/process",
                       "oidc_audience": config.worker.origin,
                       "oidc_service_account": config.task_invoker_service_account,
                       "payload_contract": "JSON event_id UUID only; no documents, secrets or spending authority."},
        "scheduled_repair": {
            "name": f"projects/{config.project_id}/locations/{config.region}/jobs/{config.queue_name}-repair",
            "schedule": f"*/{config.repair_schedule_minutes} * * * *", "time_zone": "UTC",
            "http_method": "POST", "target_url": config.worker.origin + "/tasks/relay",
            "body": None,
            "oidc_audience": config.worker.origin, "oidc_service_account": config.scheduler_service_account,
            "maximum_batch_size": config.repair_batch_size, "attempt_deadline_seconds": 120,
            "relay_start_budget_seconds": 75,
            "relay_elapsed_time_hard_bound": False,
            "max_retry_attempts": 1, "implemented": True,
            "handler_contract": "Repair lost deliveries and relay committed notifications without provider execution.",
        },
        "iam_bindings_to_review": bindings,
        "artifacts": config.artifacts.model_dump(mode="json"),
        "external_controls": config.external_controls.model_dump(mode="json"),
        "auth0": {"issuer": config.oidc_issuer, "client_id": config.oidc_client_id,
                  "google_connection": config.oidc_google_connection,
                  "email_connection": config.oidc_email_connection,
                  "callback_urls": list(config.callback_urls), "logout_urls": list(config.logout_urls)},
        "provider_policy_ids": {"llamaparse": str(config.llama_policy_id), "sarvam": str(config.sarvam_policy_id)},
        "platform_checks": [
            "Verify the Cloud Tasks service agent can generate tokens for the dedicated task identity.",
            "Verify the Cloud Scheduler service agent token permissions and route-level scheduler identity restriction.",
            "Verify internal ingress accepts the same-project queue at the worker's default run.app URL.",
            "Verify health probes and client-IP handling against the exact managed ingress contract.",
            "Treat request/instance limits as capacity controls, not a spending guarantee or execution mutex.",
        ],
        "unresolved_gates": list(BLOCKERS),
    }


def validate_runtime_port(config: CloudRunConfig, role: str, environ: Mapping[str, str]) -> int:
    """Require the reviewed platform port."""
    if role not in {"api", "worker"}:
        raise CloudRunConfigurationError("Unknown Cloud Run role")
    raw = environ.get("PORT")
    if not isinstance(raw, str) or not re.fullmatch(r"[1-9][0-9]{3,4}", raw):
        raise CloudRunConfigurationError("Cloud Run PORT must match the reviewed service port")
    service = config.api if role == "api" else config.worker
    if int(raw) != service.port:
        raise CloudRunConfigurationError("Cloud Run PORT must match the reviewed service port")
    return service.port


def _unique_json(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise CloudRunConfigurationError("Duplicate configuration key")
        value[key] = item
    return value


def load_config(path: Path) -> CloudRunConfig:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_CONFIG_BYTES:
                raise ValueError()
            raw = stream.read(MAX_CONFIG_BYTES + 1)
        if not raw or len(raw) > MAX_CONFIG_BYTES:
            raise ValueError()
        return CloudRunConfig.model_validate(json.loads(raw, object_pairs_hook=_unique_json))
    except Exception:
        # Pydantic's ordinary message includes input values, which could contain
        # a mistakenly pasted secret. The CLI must not echo any such value.
        raise CloudRunConfigurationError("Cloud Run configuration is invalid; check the documented contract") from None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("validate", "plan"))
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        result = review_plan(config) if args.command == "plan" else {
            "configuration_valid": True, "deployment_ready": False, "apply_supported": False, "network_calls": 0,
        }
        print(json.dumps(result, sort_keys=True, indent=2))
        return 0
    except CloudRunConfigurationError as exc:
        print(json.dumps({"configuration_error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
