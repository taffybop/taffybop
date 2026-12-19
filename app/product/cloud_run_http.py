"""Private Cloud Run task ingress and workload identity.

Cloud Run IAM must require authentication and allow only the two invokers.
Cloud Tasks and Scheduler send signed OIDC tokens in Authorization. Never trust
task headers, an unsigned token, or X-Serverless-Authorization as caller identity.
The latter can arrive with its signature removed by Cloud Run.

Process and repair callbacks must finish durable work before returning. An
exception means delivery may be retried. Neither a token nor an event ID is
authorization to submit a provider request.
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from typing import Awaitable, Callable
from uuid import UUID

import httpx
from joserfc import jwt
from joserfc.jwk import RSAKey
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from app.product.cloud_run_config import CloudRunConfig


_METADATA = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/"
_GOOGLE_JWKS = "https://www.googleapis.com/oauth2/v3/certs"
_SERVICE_ACCOUNT = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]@[a-z][a-z0-9-]{4,28}[a-z0-9]\.iam\.gserviceaccount\.com")
_KID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_JWT = re.compile(r"Bearer ([A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)")
_NO_CACHE = {"Cache-Control": "no-store"}
_MAX_BODY = 256
_AUTH_TIMEOUT = 10
_PROCESS_TIMEOUT = 155
_REPAIR_TIMEOUT = 100


class WorkloadIdentityError(RuntimeError):
    def __init__(self):
        super().__init__("Cloud service identity is unavailable")


class _InvalidToken(ValueError):
    pass


class _WrongRole(ValueError):
    pass


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate key")
        value[key] = item
    return value


class _StrictJSON(json.JSONDecoder):
    def __init__(self, **kwargs):
        super().__init__(object_pairs_hook=_unique, **kwargs)


def _transport(transport):
    if transport is not None and not isinstance(transport, httpx.MockTransport):
        raise ValueError("Only an in-memory test transport may be injected")
    return transport


async def _get(url, transport, *, limit, metadata=False):
    """Only called with module-owned URLs, never a token-supplied key URI."""
    headers = {"Accept-Encoding": "identity"}
    if metadata:
        headers["Metadata-Flavor"] = "Google"
    async with httpx.AsyncClient(transport=transport, timeout=3, follow_redirects=False,
                                 trust_env=False) as client:
        async with client.stream("GET", url, headers=headers) as response:
            if (response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity"
                    or metadata and response.headers.get("metadata-flavor") != "Google"):
                raise WorkloadIdentityError()
            data = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=4096):
                if len(data) + len(chunk) > limit:
                    raise WorkloadIdentityError()
                data.extend(chunk)
            return bytes(data), response.headers


class MetadataAccessToken:
    """Short-lived OAuth tokens exclusively from the attached service identity."""

    def __init__(self, expected_service_account: str, *, transport=None):
        if not isinstance(expected_service_account, str) or not _SERVICE_ACCOUNT.fullmatch(expected_service_account):
            raise ValueError("Use a dedicated service identity")
        self._expected = expected_service_account
        self._transport = _transport(transport)

    def bound_to(self, service_account: str, *, offline: bool) -> bool:
        """Check role and transport before mixing identity with a service client."""
        return self._expected == service_account and (self._transport is not None) == offline

    async def verify_identity(self) -> None:
        try:
            async with asyncio.timeout(4):
                raw, _ = await _get(_METADATA + "email", self._transport, limit=256, metadata=True)
                if raw.decode("ascii").rstrip("\r\n") != self._expected:
                    raise WorkloadIdentityError()
        except Exception:
            raise WorkloadIdentityError() from None

    async def __call__(self) -> str:
        try:
            async with asyncio.timeout(8):
                await self.verify_identity()
                raw, _ = await _get(_METADATA + "token", self._transport, limit=32768, metadata=True)
                value = json.loads(raw, cls=_StrictJSON)
                token = value["access_token"]
                if (value["token_type"] != "Bearer" or type(value["expires_in"]) is not int
                        or value["expires_in"] <= 0 or not isinstance(token, str)
                        or not re.fullmatch(r"[!-~]{1,16384}", token)):
                    raise WorkloadIdentityError()
                return token
        except Exception:
            raise WorkloadIdentityError() from None


class _GoogleKeys:
    """Cache public keys briefly within Google's advertised lifetime."""

    def __init__(self, transport):
        self._transport = _transport(transport)
        self._keys = {}
        self._expires = 0.0

    async def get(self, kid):
        if time.monotonic() >= self._expires or kid not in self._keys:
            try:
                raw, headers = await _get(_GOOGLE_JWKS, self._transport, limit=65536)
                entries = json.loads(raw, cls=_StrictJSON)["keys"]
                if not isinstance(entries, list) or not 1 <= len(entries) <= 32:
                    raise WorkloadIdentityError()
                keys = {}
                for item in entries:
                    if (item.get("kty") != "RSA" or item.get("alg") != "RS256"
                            or item.get("use") != "sig"):
                        continue
                    name = item["kid"]
                    if not _KID.fullmatch(name) or name in keys:
                        raise WorkloadIdentityError()
                    keys[name] = RSAKey.import_key({key: item[key] for key in ("kty", "n", "e", "kid")})
                if not keys:
                    raise WorkloadIdentityError()
                cache = headers.get("cache-control", "").lower()
                max_age = re.search(r"(?:^|,\s*)max-age=([0-9]+)(?:,|$)", cache)
                ttl = 0
                if max_age and "no-store" not in cache and "no-cache" not in cache:
                    ttl = max(0, min(300, int(max_age[1]) - max(0, int(headers.get("age", "0")))))
                self._keys, self._expires = keys, time.monotonic() + ttl
            except Exception:
                raise WorkloadIdentityError() from None
        if kid not in self._keys:
            raise _InvalidToken()
        return self._keys[kid]


async def _verify(request, keys, audience, expected_email):
    headers = request.headers.getlist("authorization")
    if (len(headers) != 1 or len(headers[0]) > 16384 or "x-serverless-authorization" in request.headers
            or not (match := _JWT.fullmatch(headers[0]))):
        raise _InvalidToken()
    token = match[1]
    try:
        encoded = token.split(".", 1)[0]
        header = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)), cls=_StrictJSON)
        if (not isinstance(header, dict) or set(header) - {"alg", "typ", "kid"}
                or header.get("alg") != "RS256" or header.get("typ", "JWT") != "JWT"
                or not _KID.fullmatch(header["kid"])):
            raise _InvalidToken()
        key = await keys.get(header["kid"])
        claims = jwt.decode(token, key, algorithms=["RS256"], decoder_cls=_StrictJSON).claims
        now = time.time()
        iat, exp = claims["iat"], claims["exp"]
        if (claims["iss"] != "https://accounts.google.com" or claims["aud"] != audience
                or type(iat) is not int or type(exp) is not int or iat > now + 30 or exp <= now
                or not 0 < exp - iat <= 3600
                or "nbf" in claims and (type(claims["nbf"]) is not int or claims["nbf"] > now)
                or not re.fullmatch(r"[0-9]{1,64}", claims["sub"])
                or claims.get("email_verified") is not True):
            raise _InvalidToken()
    except WorkloadIdentityError:
        raise
    except Exception:
        raise _InvalidToken() from None
    if claims.get("email") != expected_email:
        raise _WrongRole()


async def _event(request: Request, *, scheduled: bool) -> UUID | None:
    if request.scope.get("query_string") or "content-encoding" in request.headers:
        raise ValueError()
    lengths = request.headers.getlist("content-length")
    if lengths and (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,8}", lengths[0])):
        raise ValueError()
    if lengths and int(lengths[0]) > _MAX_BODY:
        raise OverflowError()
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > _MAX_BODY:
            raise OverflowError()
        data.extend(chunk)
    if lengths and int(lengths[0]) != len(data):
        raise ValueError()
    if scheduled:
        if data:
            raise ValueError()
        return None
    if request.headers.getlist("content-type") != ["application/json"]:
        raise ValueError()
    value = json.loads(data.decode("utf-8"), cls=_StrictJSON)
    if not isinstance(value, dict) or set(value) != {"event_id"} or not isinstance(value["event_id"], str):
        raise ValueError()
    event = UUID(value["event_id"])
    if event.int == 0 or str(event) != value["event_id"]:
        raise ValueError()
    return event


def create_worker_app(config: CloudRunConfig, *, process: Callable[[UUID], Awaitable[object]],
                      repair: Callable[[], Awaitable[object]], transport=None) -> Starlette:
    """Construct a private application without any public product or auth routes."""
    config = CloudRunConfig.model_validate(config.model_dump())
    keys = _GoogleKeys(transport)

    async def health(request):
        return JSONResponse({"status": "ok"}, headers=_NO_CACHE)

    async def handle(request, *, scheduled):
        expected = config.scheduler_service_account if scheduled else config.task_invoker_service_account
        try:
            async with asyncio.timeout(_AUTH_TIMEOUT):
                await _verify(request, keys, config.worker.origin, expected)
                event = await _event(request, scheduled=scheduled)
        except _InvalidToken:
            return Response(status_code=401, headers=_NO_CACHE)
        except _WrongRole:
            return Response(status_code=403, headers=_NO_CACHE)
        except OverflowError:
            return Response(status_code=413, headers=_NO_CACHE)
        except ValueError:
            return Response(status_code=400, headers=_NO_CACHE)
        except Exception:
            return Response(status_code=503, headers=_NO_CACHE)
        try:
            async with asyncio.timeout(_REPAIR_TIMEOUT if scheduled else _PROCESS_TIMEOUT):
                if scheduled:
                    await repair()
                else:
                    await process(event)
        except Exception:
            # Do not return or log provider errors, SQL, identity claims or task data.
            return Response(status_code=503, headers=_NO_CACHE)
        return Response(status_code=200, headers=_NO_CACHE)

    async def process_task(request):
        return await handle(request, scheduled=False)

    async def repair_queue(request):
        return await handle(request, scheduled=True)

    app = Starlette(routes=[Route("/healthz", health, methods=["GET"]),
                            Route("/tasks/process", process_task, methods=["POST"]),
                            Route("/tasks/relay", repair_queue, methods=["POST"])])
    app.router.redirect_slashes = False
    return app
