"""Offline browser-origin contract for the two deployment modes."""
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit
import runpy
import time

from fastapi.testclient import TestClient
from joserfc.jwk import RSAKey
from joserfc import jwt
import httpx
import pytest

from app.product.cloud_run_api import create_cloud_api
from app.product.cloud_run_config import CloudRunConfig
from app.product.auth import OAuthStateCache

APP = "https://app.taffybop.io"
API = "https://taffybop-api-1061605672294.asia-south1.run.app"
HINT = {"X-TaffyBop-Route": "app.taffybop.io"}
SMOKE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "cloud-run/container_smoke.py"))


def create(origin=APP):
    fixture = SMOKE["ReadOnlyFixture"]()
    data = SMOKE["synthetic_config"](fixture).model_dump()
    data["api"]["origin"] = origin
    data["callback_urls"] = [origin + "/auth/callback"]
    data["logout_urls"] = [origin + "/"]
    cfg = CloudRunConfig.model_validate(data)
    deps = SMOKE["synthetic_dependencies"](cfg, fixture)
    return create_cloud_api(cfg, **deps), cfg


def test_host_boundary_and_bookmarks():
    app, _ = create()
    with TestClient(app, base_url=API, follow_redirects=False) as c:
        assert c.get("/readyz").status_code == 200
        assert c.get("/v2/account", headers=HINT).status_code == 401
        for host in ("app.taffybop.io", "taffybop.io", "other.run.app"):
            assert c.get("/auth/config", headers={**HINT,"host":host}).status_code == 421
        assert c.get("/auth/config", headers={"X-Forwarded-Host":"app.taffybop.io"}).status_code == 421
        assert c.get("/auth/config", headers=list(HINT.items())*2).status_code == 421
        old = c.get("/documents?private=ignored")
        assert old.status_code == 302 and old.headers["location"] == APP + "/documents"
        assert old.headers["referrer-policy"] == "no-referrer"
        assert c.get("/auth/callback?state=old&code=ignored").status_code == 421
        assert c.post("/auth/logout", headers={"origin":API}).status_code == 421
    original, _ = create(API)
    with TestClient(original, base_url=API, follow_redirects=False) as c:
        assert c.get("/auth/config").status_code == 200
        assert c.get("/auth/config", headers={"host":"app.taffybop.io"}).status_code == 421


@pytest.mark.parametrize("entry", ["login/google", "login/email", "signup/email"])
def test_edge_login_and_logout(monkeypatch, entry):
    state = {}

    async def store(self, key, value, expires):
        state[key] = value

    async def consume(self, key):
        return state.pop(key, None)

    monkeypatch.setattr(OAuthStateCache, "set", store)
    monkeypatch.setattr(OAuthStateCache, "get", consume)
    monkeypatch.setattr(OAuthStateCache, "delete", consume)
    app, cfg = create()
    issuer = cfg.oidc_issuer
    key = RSAKey.generate_key(2048, parameters={"kid":"fixture"})
    identity = app.state.product_api_service.identity.repository
    monkeypatch.setattr(identity, "admit_login", Mock())
    monkeypatch.setattr(identity, "establish_session", Mock(return_value=("sample", "synthetic-session")))
    monkeypatch.setattr(identity, "revoke_session", Mock())
    monkeypatch.setattr(app.state.product_operational_runtime, "ensure_owner", Mock())

    def provider(req):
        assert req.url.host == urlsplit(issuer).hostname
        if req.url.path.endswith("openid-configuration"):
            return httpx.Response(200,json={"issuer":issuer,"authorization_endpoint":issuer+"authorize",
                "token_endpoint":issuer+"token","jwks_uri":issuer+"jwks","response_types_supported":["code"],
                "id_token_signing_alg_values_supported":["RS256"]})
        if req.url.path == "/jwks":
            return httpx.Response(200,json={"keys":[key.as_dict(private=False)]})
        assert req.url.path == "/token"
        assert parse_qs(req.content.decode())["redirect_uri"] == [APP+"/auth/callback"]
        claims = {"iss":issuer,"sub":"fixture","aud":cfg.oidc_client_id,"exp":int(time.time())+600,
                  "iat":int(time.time()),"nonce":query["nonce"][0],"email":"fixture@example.com","email_verified":True}
        signed = jwt.encode({"alg":"RS256","kid":"fixture"},claims,key)
        return httpx.Response(200,json={"access_token":"synthetic-access-token","token_type":"Bearer",
                                        "expires_in":600,"id_token":signed})
    app.state.oidc_client.client_kwargs["transport"] = httpx.MockTransport(provider)
    with TestClient(app, base_url=API, headers=HINT, follow_redirects=False) as c:
        login = c.get("/auth/"+entry, headers={"X-Forwarded-Host":"example.invalid"})
        assert login.status_code == 302
        query = parse_qs(urlsplit(login.headers["location"]).query)
        assert query["redirect_uri"] == [APP+"/auth/callback"]
        assert "Domain=" not in login.headers["set-cookie"]
        callback = c.get("/auth/callback", params={"state":query["state"][0],"code":"fixture"},
                         headers={"Sec-Fetch-Site":"cross-site","Sec-Fetch-Mode":"navigate"})
        assert callback.status_code == 303 and callback.headers["location"] == "/documents"
        assert len(callback.headers.get_list("set-cookie")) == 2
        assert "Domain=" not in callback.headers["set-cookie"]
        for origin in (API, "https://taffybop.io", "https://example.invalid"):
            assert c.post("/auth/logout", headers={"Origin":origin}).status_code == 403
        assert c.post("/auth/logout", headers={"Origin":APP}).status_code == 204
        identity.revoke_session.assert_called_once_with("synthetic-session")
