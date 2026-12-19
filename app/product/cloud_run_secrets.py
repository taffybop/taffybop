"""Load one validated role's pinned Google Secret Manager versions at cold start.

Secrets remain bytes in memory. No fallback to local files, environment variables,
other versions or another service identity. A failure discards the entire set.
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
from typing import Awaitable, Callable

import httpx

from app.product.cloud_run_config import CloudRunConfig
from app.product.cloud_run_http import MetadataAccessToken, _get, _StrictJSON, _transport


_PROJECT = "http://metadata.google.internal/computeMetadata/v1/project/"
_SECRET_MANAGER = "https://secretmanager.googleapis.com/v1/"
_MAX_DATA = 65_536
_MAX_RESPONSE = 96 * 1024  # 64 KiB in base64 plus the JSON envelope.
_LOAD_TIMEOUT = 20


class CloudRunSecretError(RuntimeError):
    """One safe diagnostic, including on token, network or decoding failures."""


def _crc32c(data: bytes) -> int:
    # Reflected Castagnoli polynomial. Python's zlib.crc32 uses a different one.
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0x82F63B78 if crc & 1 else 0)
    return crc ^ 0xFFFFFFFF


async def _project_number(project_id, transport):
    # Secret Manager can canonicalize the project ID in a response to its
    # project number. Never accept an arbitrary number or a different project.
    raw, _ = await _get(_PROJECT + "project-id", transport, limit=64, metadata=True)
    if raw.decode("ascii").rstrip("\r\n") != project_id:
        raise ValueError()
    raw, _ = await _get(_PROJECT + "numeric-project-id", transport, limit=64, metadata=True)
    number = raw.decode("ascii").rstrip("\r\n")
    if not re.fullmatch("[1-9][0-9]{0,19}", number):
        raise ValueError()
    return number


async def _version(client, reference, project_number):
    async with client.stream("GET", _SECRET_MANAGER + reference + ":access") as response:
        if (response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity"
                or response.headers.get("content-type", "").split(";", 1)[0].lower() != "application/json"):
            raise ValueError()
        body = bytearray()
        async for chunk in response.aiter_bytes(chunk_size=4096):
            if len(body) + len(chunk) > _MAX_RESPONSE:
                raise ValueError()
            body.extend(chunk)
    value = json.loads(body.decode("utf-8"), cls=_StrictJSON)
    numbered = "projects/" + project_number + "/" + reference.split("/", 2)[2]
    if value["name"] not in (reference, numbered):
        raise ValueError()
    payload = value["payload"]
    data = base64.b64decode(payload["data"], validate=True)
    if (not 0 < len(data) <= _MAX_DATA or base64.b64encode(data).decode("ascii") != payload["data"]
            or payload["dataCrc32c"] != str(_crc32c(data))):
        raise ValueError()
    return data


async def _load(config, role, token, transport):
    transport = _transport(transport)
    if role not in ("api", "worker"):
        raise ValueError()
    # Revalidate and snapshot the nested secret dictionaries before the first await.
    config = CloudRunConfig.model_validate(config.model_dump())
    service = config.api if role == "api" else config.worker
    if isinstance(token, MetadataAccessToken):
        if not token.bound_to(service.service_account, offline=transport is not None):
            raise ValueError()
    elif transport is None:
        raise ValueError()
    number = await _project_number(config.project_id, transport)
    bearer = await token()
    if not isinstance(bearer, str) or not re.fullmatch(r"[!-~]{1,16384}", bearer):
        raise ValueError()
    headers = {"Authorization": "Bearer " + bearer, "Accept-Encoding": "identity"}
    async with httpx.AsyncClient(transport=transport, headers=headers, trust_env=False,
                                 follow_redirects=False, timeout=4) as client:
        return {name: await _version(client, reference, number)
                for name, reference in sorted(service.secrets.items())}


async def load_secrets(config: CloudRunConfig, role: str, *,
                       token: Callable[[], Awaitable[str]], transport=None) -> dict[str, bytes]:
    """Return only the role's checked secrets. The deadline covers all requests."""
    try:
        async with asyncio.timeout(_LOAD_TIMEOUT):
            return await _load(config, role, token, transport)
    except Exception:
        # Raise outside the handler so even the exception context cannot retain
        # token headers, decoded payloads, validation inputs or response bodies.
        pass
    raise CloudRunSecretError("Cloud Run secrets are unavailable")
