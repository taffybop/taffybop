"""Content-free request correlation; never log query strings or credentials."""
import json
import logging
from time import perf_counter
from uuid import uuid4


class RequestTelemetry:
    def __init__(self, app):
        self.app = app
        self.logger = logging.getLogger("uvicorn.error")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        identity = uuid4().hex
        start = perf_counter()
        status = 500

        async def correlated_send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = [(k,v) for k,v in message.get("headers",()) if k.lower()!=b"x-request-id"]
                message = {**message,"headers":[*headers,(b"x-request-id",identity.encode())]}
            await send(message)

        try:
            await self.app(scope, receive, correlated_send)
        finally:
            # FastAPI supplies the declared route pattern after routing. Never
            # substitute the original path, query, headers, user or exception.
            route = getattr(scope.get("route"), "path", "unmatched")
            method = scope.get("method", "OTHER")
            if method not in {"GET","POST","PUT","PATCH","DELETE","HEAD","OPTIONS","TRACE","CONNECT"}:
                method = "OTHER"
            self.logger.info(json.dumps({"event":"http_request","request_id":identity,
                "route":route,"method":method,"status":status,
                "duration_ms":round((perf_counter()-start)*1000,3)},separators=(",",":")))
