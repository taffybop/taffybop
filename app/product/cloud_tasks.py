"""One bounded Cloud Tasks notification, never a provider dispatch.

The caller supplies a short-lived Google access token through its service
identity. This module never searches local credentials, reads app secrets, or
provisions a queue. A lost HTTP acknowledgement may be retried with the same
event ID; task acceptance is not evidence that document processing completed.
This adapter is not wired into the running local application.
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import inspect
import re
import time
from typing import Awaitable, Callable
from urllib.parse import urlsplit
from uuid import UUID

import httpx

PUBLISH_TIMEOUT_SECONDS = 20
RELAY_BUDGET_SECONDS = 75


class TaskPublishError(RuntimeError):
    """Fixed safe diagnostics; no token, response body, or request URL."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class CloudTasksTarget:
    project_id: str
    region: str
    queue_id: str
    worker_origin: str
    invoker_service_account: str
    dispatch_deadline_seconds: int = 180

    def __post_init__(self):
        if (not isinstance(self.project_id, str)
                or re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", self.project_id) is None
                or self.region != "asia-south1"
                or not isinstance(self.queue_id, str)
                or re.fullmatch(r"[a-z][a-z0-9-]{0,62}", self.queue_id) is None):
            raise ValueError("Use an explicit Mumbai project and queue")
        try:
            from app.product.cloud_run_config import exact_https_origin
            exact_https_origin(self.worker_origin)
            url = urlsplit(self.worker_origin)
            if (url.scheme != "https" or not url.hostname or url.port is not None
                    or url.path or url.query or url.fragment or url.username or url.password
                    or re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.run\.app", url.hostname) is None
                    or self.worker_origin != "https://" + url.hostname):
                raise ValueError()
        except (ValueError, TypeError, AttributeError):
            raise ValueError("Use the exact private Cloud Run HTTPS origin") from None
        suffix = "@" + self.project_id + ".iam.gserviceaccount.com"
        if (not isinstance(self.invoker_service_account, str)
                or not self.invoker_service_account.endswith(suffix)
                or re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", self.invoker_service_account[:-len(suffix)]) is None):
            raise ValueError("Use the dedicated same-project task invoker")
        if type(self.dispatch_deadline_seconds) is not int or not 120 <= self.dispatch_deadline_seconds <= 300:
            raise ValueError("Use a bounded worker dispatch deadline")

    @property
    def queue(self) -> str:
        return f"projects/{self.project_id}/locations/{self.region}/queues/{self.queue_id}"


class CloudTasksPublisher:
    """No retries, redirects or ambient proxy credentials; one named task only."""

    def __init__(self, target: CloudTasksTarget, access_token: Callable[[], Awaitable[str]], *, transport=None):
        if (not isinstance(target, CloudTasksTarget) or not callable(access_token)
                or not (inspect.iscoroutinefunction(access_token)
                        or inspect.iscoroutinefunction(getattr(access_token, "__call__", None)))):
            raise ValueError("An explicit task target and asynchronous token provider are required")
        if transport is not None and not isinstance(transport, httpx.MockTransport):
            raise ValueError("Only an in-memory test transport may be injected")
        self.target, self._access_token, self._transport = target, access_token, transport

    def publish(self, event_id: UUID, *, due_at: datetime) -> str:
        """Synchronous callers only; ASGI callers use publish_async instead."""
        return asyncio.run(self.publish_async(event_id, due_at=due_at))

    async def publish_async(self, event_id: UUID, *, due_at: datetime) -> str:
        # This includes token acquisition and the entire streamed HTTP body,
        # unlike socket timeouts which restart on each successful read.
        try:
            async with asyncio.timeout(PUBLISH_TIMEOUT_SECONDS):
                return await self._publish(event_id, due_at=due_at)
        except TimeoutError:
            raise TaskPublishError("task_acceptance_unknown") from None

    async def _publish(self, event_id: UUID, *, due_at: datetime) -> str:
        """Return accepted/already_exists; neither outcome means work finished."""
        from app.product.cloud_run_outbox import task_id
        if not isinstance(event_id, UUID):
            raise TypeError("Notification identity must be a UUID")
        if not isinstance(due_at, datetime) or due_at.tzinfo is None or due_at.utcoffset() is None:
            raise ValueError("The notification deadline must be timezone-aware")
        name = self.target.queue + "/tasks/" + task_id(event_id)
        payload = json.dumps({"event_id": str(event_id)}, separators=(",", ":")).encode()
        request = {"task": {
            "name": name,
            "scheduleTime": due_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "dispatchDeadline": f"{self.target.dispatch_deadline_seconds}s",
            "httpRequest": {
                "httpMethod": "POST", "url": self.target.worker_origin + "/tasks/process",
                "headers": {"Content-Type": "application/json"},
                "body": base64.b64encode(payload).decode(),
                "oidcToken": {"serviceAccountEmail": self.target.invoker_service_account,
                              "audience": self.target.worker_origin},
            },
        }, "responseView": "BASIC"}
        try:
            token = await self._access_token()
        except Exception:
            raise TaskPublishError("task_identity_unavailable") from None
        if (not isinstance(token, str) or not 1 <= len(token) <= 16384
                or any(ord(c) < 33 or ord(c) > 126 for c in token)):
            raise TaskPublishError("task_identity_unavailable")
        try:
            async with httpx.AsyncClient(transport=self._transport, trust_env=False, follow_redirects=False,
                              timeout=httpx.Timeout(10, connect=3, pool=3)) as client:
                async with client.stream("POST", "https://cloudtasks.googleapis.com/v2/" + self.target.queue + "/tasks",
                                   json=request, headers={"Authorization": "Bearer " + token}) as response:
                    body = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=4096):
                        body.extend(chunk)
                        if len(body) > 65536:
                            raise TaskPublishError("task_acceptance_unknown")
                    status = response.status_code
                    try:
                        value = json.loads(body)
                    except (ValueError, UnicodeDecodeError):
                        raise TaskPublishError("task_acceptance_unknown") from None
                    if status == 200 and isinstance(value, dict) and value.get("name") == name:
                        return "accepted"
                    if status == 200:
                        raise TaskPublishError("task_acceptance_unknown")
                    if (status == 409 and isinstance(value, dict) and isinstance(value.get("error"), dict)
                            and value["error"].get("status") == "ALREADY_EXISTS"):
                        return "already_exists"
                    if status in {401, 403}:
                        raise TaskPublishError("task_access_denied")
                    if status == 429 or status >= 500:
                        raise TaskPublishError("task_service_unavailable")
                    raise TaskPublishError("task_response_invalid")
        except TaskPublishError:
            raise
        except Exception:
            # Timeout may follow accepted creation. The outbox must retain its
            # ID and retry that exact ID, never infer that no task exists.
            raise TaskPublishError("task_acceptance_unknown") from None


def relay_once(outbox, publisher: CloudTasksPublisher, *, limit: int = 1) -> dict[str, int]:
    return asyncio.run(relay_async(outbox, publisher, limit=limit))


async def relay_async(outbox, publisher: CloudTasksPublisher, *, limit: int = 1) -> dict[str, int]:
    """Relay at most three notifications; claim each only immediately before I/O.

    No thread or background loop survives the caller's request. The scheduled
    repair path must invoke this again for pending/expired relay claims. Google
    delivery retries still require idempotent processing at the worker.
    """
    from app.product.cloud_run_outbox import OutboxClaimLost
    if type(limit) is not int or not 1 <= limit <= 3:
        raise ValueError("Use a finite notification relay batch")
    counts = {"accepted": 0, "already_exists": 0, "deferred": 0, "claim_lost": 0}
    deadline = time.monotonic() + RELAY_BUDGET_SECONDS
    for _ in range(limit):
        if time.monotonic() + PUBLISH_TIMEOUT_SECONDS >= deadline:
            break
        claims = outbox.claim(limit=1, lease_seconds=60)
        if not claims:
            break
        claim = claims[0]
        try:
            try:
                result = await publisher.publish_async(claim.event_id, due_at=claim.available_at)
            except TaskPublishError as exc:
                category = ("transport_unknown" if exc.code == "task_acceptance_unknown" else
                            "retryable" if exc.code in {"task_service_unavailable", "task_identity_unavailable"}
                            else "rejected")
                outbox.retry(claim.event_id, claim.claim_token,
                             delay_seconds=min(300, 5 * 2 ** min(claim.attempt, 6)), error_code=category)
                counts["deferred"] += 1
            else:
                if result not in {"accepted", "already_exists"}:
                    raise ValueError("Unknown task acceptance outcome")
                outbox.acknowledge(claim.event_id, claim.claim_token)
                counts[result] += 1
        except OutboxClaimLost:
            # Another relay owns the event now. Do not acknowledge its lease.
            counts["claim_lost"] += 1
    return counts
