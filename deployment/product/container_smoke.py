"""Provider-free container check: lean imports, UI files and real nginx boundary.

Run in a fresh image, without deployment configuration or any credentials:
  docker run --rm --network none --user 10001:10001 --entrypoint python IMAGE \
    deployment/product/container_smoke.py

The only sockets are container loopback. This does not qualify hosted storage,
Auth0, provider execution, Render routing or resource capacity.
"""
from __future__ import annotations

import argparse
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
HOST = "staging.example.test"


def check_imports_and_ui():
    from app.product import hosted_bootstrap, hosted_staging, server
    from fastapi.testclient import TestClient
    import pypdfium2
    from PIL import Image

    with TestClient(server.app) as client:
        assert client.get("/healthz").status_code == 200
        for method, path in (
            ("GET", "/readyz"), ("GET", "/auth/login/google"), ("GET", "/auth/callback"),
            ("POST", "/v2/documents/00000000-0000-0000-0000-000000000001/process"),
            ("POST", "/v2/extractions"),
        ):
            # All exist, but an unconfigured fresh image must not admit work.
            assert client.request(method, path).status_code == 503, path
    for page in ("index.html", "documents/index.html", "extract/index.html",
                 "sign-in/index.html", "sign-up/index.html", "account/index.html"):
        if not (ROOT / "public" / page).is_file():
            raise AssertionError("Product UI file missing from image: " + page)
    if any(name in sys.modules for name in ("torch", "docling", "transformers")):
        raise AssertionError("The lean image imported a legacy model runtime")
    if not hasattr(hosted_staging, "HostedRuntime") or not pypdfium2.PdfDocument:
        raise AssertionError("Product launcher or PDF runtime is missing")
    assert hosted_bootstrap.UID == hosted_bootstrap.GID == 10001
    with Image.new("RGB", (1, 1), "white") as picture:
        assert picture.size == (1, 1)


class Echo(BaseHTTPRequestHandler):
    requests = 0

    def do_GET(self):
        type(self).requests += 1
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        result = json.dumps({"path": self.path, "body": body.decode("ascii"),
                             "headers": dict(self.headers.items())}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(result)))
        self.end_headers()
        self.wfile.write(result)

    do_POST = do_GET

    def log_message(self, *args):
        pass


def request(port, *, host=HOST, headers=None, body=None, method="GET"):
    connection = HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request(method, "/probe?value=synthetic", body=body,
                           headers={"Host": host, **(headers or {})})
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def check_proxy(nginx: str, template: Path):
    with socket.socket() as selected:
        selected.bind(("127.0.0.1", 0))
        port = selected.getsockname()[1]
    upstream = ThreadingHTTPServer(("127.0.0.1", 8081), Echo)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    try:
        with tempfile.TemporaryDirectory(prefix="taffybop-proxy-smoke-") as directory:
            config = Path(directory) / "nginx.conf"
            config.write_text(template.read_text().replace("__TAFFYBOP_HOST__", HOST)
                              .replace("__TAFFYBOP_PORT__", str(port)))
            config.chmod(0o600)
            subprocess.run([nginx, "-t", "-c", str(config)], check=True,
                           capture_output=True, timeout=5)
            child = subprocess.Popen([nginx, "-c", str(config), "-g", "daemon off;"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                deadline = time.monotonic() + 5
                while True:
                    try:
                        assert request(port)[0] == 200
                        break
                    except OSError:
                        if child.poll() is not None or time.monotonic() >= deadline:
                            raise AssertionError("nginx did not become ready") from None
                        time.sleep(0.05)

                status, raw = request(port, host=HOST + ":443", method="POST", body=b"field=value", headers={
                    "Forwarded": "for=evil;host=evil;proto=http",
                    "X-Forwarded-For": "1.2.3.4", "X-Forwarded-Proto": "http",
                    "X-Forwarded-Host": "attacker.test", "X-Forwarded-Anything": "untrusted",
                    "X-Real-IP": "1.2.3.4", "Cookie": "session=synthetic",
                    "Authorization": "Bearer synthetic", "Origin": "https://" + HOST,
                    "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "navigate",
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Idempotency-Key": "synthetic-operation",
                })
                assert status == 200
                echoed = json.loads(raw)
                received = {key.lower(): value for key, value in echoed["headers"].items()}
                assert echoed["body"] == "field=value" and echoed["path"] == "/probe?value=synthetic"
                assert received["host"] == HOST
                assert received["x-forwarded-proto"] == "https"
                assert received["x-forwarded-for"] == "127.0.0.1"
                assert not any(key in received for key in (
                    "forwarded", "x-forwarded-host", "x-forwarded-anything", "x-real-ip"))
                for key, expected in {
                    "cookie": "session=synthetic", "authorization": "Bearer synthetic",
                    "origin": "https://" + HOST, "sec-fetch-site": "same-origin",
                    "sec-fetch-mode": "navigate",
                    "idempotency-key": "synthetic-operation",
                }.items():
                    assert received[key] == expected

                count = Echo.requests
                for host in ("attacker.test", HOST + ".attacker.test", HOST + ":80", "localhost", ""):
                    assert request(port, host=host)[0] in {400, 421}
                assert Echo.requests == count, "Invalid Host reached the API"
                status, raw = request(port, headers={"Origin": "https://attacker.test", "Sec-Fetch-Site": "cross-site"})
                received = {key.lower(): value for key, value in json.loads(raw)["headers"].items()}
                assert status == 200 and received["origin"] == "https://attacker.test"
                assert received["sec-fetch-site"] == "cross-site", "Proxy hid the CSRF evidence"

                count = Echo.requests
                assert request(port, method="POST", headers={"Content-Length": str(12 * 1024 * 1024)})[0] == 413
                assert Echo.requests == count, "Oversized body reached the API"
            finally:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
    finally:
        upstream.shutdown()
        upstream.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nginx", default="/usr/sbin/nginx")
    parser.add_argument("--template", type=Path, default=ROOT / "deployment/product/nginx.conf.template")
    args = parser.parse_args()
    if os.geteuid() != 10001 or os.getegid() != 10001:
        raise AssertionError("Run the container smoke as the production uid/gid10001")
    check_imports_and_ui()
    check_proxy(args.nginx, args.template)
    print(json.dumps({"lean_imports": True, "product_ui": True, "real_proxy_boundary": True,
                      "provider_calls": 0, "database_calls": 0, "external_network_calls": 0}))


if __name__ == "__main__":
    main()
