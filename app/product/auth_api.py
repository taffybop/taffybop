"""OIDC browser entry points and session-only API key management."""

import logging
from uuid import UUID

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import JSONResponse, RedirectResponse, Response

from app.product.auth import (
    AuthenticationError, IdentityRepository, KeyCreate, OAuthStateCache,
    OIDCSettings, SESSION_COOKIE, SessionIdentity, VerifiedIdentityProfile,
)
from app.product.repository import ResourceNotFound

auth_router = APIRouter(prefix="/auth", tags=["authentication"])
key_router = APIRouter(prefix="/v2/api-keys", tags=["api-keys"])
logger = logging.getLogger(__name__)
_BROWSER_CALLBACK_ERRORS = frozenset({
    "existing_account_required", "email_verification_required", "sign_in_failed", "sign_in_unavailable",
})


def _error(status, code, message):
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status,
                        headers={"Cache-Control": "no-store"})


def _callback_error(request, status, code, message):
    # Content negotiation affects presentation only, never authentication.
    browser_navigation = request.headers.get("sec-fetch-mode", "").lower() == "navigate"
    for accepted in request.headers.get("accept", "").split(","):
        media_type, *parameters = accepted.lower().split(";")
        if media_type.strip() != "text/html":
            continue
        try:
            quality = next((float(value.strip()) for parameter in parameters
                            for name, separator, value in [parameter.partition("=")]
                            if separator and name.strip() == "q"), 1.0)
        except ValueError:
            quality = 0.0
        browser_navigation |= 0 < quality <= 1
    if browser_navigation:
        safe_code = code if code in _BROWSER_CALLBACK_ERRORS else "sign_in_failed"
        return RedirectResponse("/sign-in?error=" + safe_code, status_code=303,
                                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
    return _error(status, code, message)


def _identity(request):
    service = getattr(request.app.state, "product_api_service", None)
    if service is None or not isinstance(service.identity, SessionIdentity):
        raise AuthenticationError("sign_in_unavailable", 503)
    return service.identity


def _signup_disabled_reason(request):
    if getattr(request.app.state, "product_signup_enabled", True) is False:
        return "New account registration is unavailable in this workspace. Sign in with an existing account."
    return None


@auth_router.get("/config")
def auth_config(request: Request):
    service = getattr(request.app.state, "product_api_service", None)
    mode = "oidc" if service and isinstance(service.identity, SessionIdentity) else "local_development" if service else "disabled"
    settings = getattr(request.app.state, "oidc_settings", None) if mode == "oidc" else None
    managed = settings is not None and settings.broker == "auth0"
    signup_disabled_reason = _signup_disabled_reason(request)
    return JSONResponse({"mode": mode, "login_url": "/auth/login" if mode == "oidc" else None,
        "google_login_url": "/auth/login/google" if managed and settings.google_connection else None,
        "email_login_url": "/auth/login/email" if managed and settings.email_connection else None,
        "email_signup_url": "/auth/signup/email" if managed and settings.email_connection and not signup_disabled_reason else None,
        "signup_disabled_reason": signup_disabled_reason,
        "email_verification_required": managed,
        "disabled_reason": (None if mode == "oidc" else "Sign-in is unavailable in this local test workspace."
                            if mode == "local_development" else "User sign-in is not configured for this workspace.")},
        headers={"Cache-Control": "no-store"})


@auth_router.get("/login")
async def login(request: Request):
    return await _login(request, "default")


@auth_router.get("/login/google")
async def google_login(request: Request):
    return await _login(request, "google")


@auth_router.get("/login/email")
async def email_login(request: Request):
    return await _login(request, "email")


@auth_router.get("/signup/email")
async def email_signup(request: Request):
    return await _login(request, "email_signup")


async def _login(request: Request, entry: str):
    phase = "request_validation"
    try:
        identity = _identity(request)
        identity.check_origin(request, allow_navigation=True)
        if request.query_params:
            raise AuthenticationError("invalid_request", 400)
        if entry == "email_signup" and (reason := _signup_disabled_reason(request)):
            return _error(403, "signup_disabled", reason)
        settings = request.app.state.oidc_settings
        parameters = settings.entry_parameters(entry)
        phase = "login_admission"
        await run_in_threadpool(identity.repository.admit_login, request.client.host if request.client else "unknown")
        client = request.app.state.oidc_client
        phase = "provider_metadata"
        metadata = await client.load_server_metadata()
        if metadata.get("issuer") != settings.issuer:
            raise AuthenticationError("sign_in_unavailable", 503)
        phase = "authorization_redirect"
        response = await client.authorize_redirect(request, identity.origin + "/auth/callback", **parameters)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response
    except AuthenticationError as exc:
        if exc.code == "sign_in_unavailable":
            return _callback_error(request, exc.status, exc.code, str(exc))
        return _error(exc.status, exc.code, str(exc))
    except Exception as exc:
        # Fixed phase/type only: driver/provider messages can contain credentials,
        # authorization URLs or private state. Never log their text or traceback.
        logger.warning("OIDC login failed phase=%s exception=%s", phase, type(exc).__name__)
        return _callback_error(request, 503, "sign_in_unavailable", "Sign-in is temporarily unavailable.")


@auth_router.get("/callback")
async def callback(request: Request):
    phase = "request_validation"
    try:
        identity = _identity(request)
        identity.check_origin(request, allow_navigation=True)
        if (len(request.query_params.getlist("state")) != 1
                or len(request.query_params.getlist("code")) != 1):
            raise AuthenticationError()
        settings = request.app.state.oidc_settings
        phase = "token_exchange"
        token = await request.app.state.oidc_client.authorize_access_token(
            request, claims_options={"iss": {"essential": True, "value": settings.issuer},
                                     "sub": {"essential": True}}, leeway=30)
        # Authlib verifies signature, issuer, audience, expiry, state and nonce.
        # Only its validated ID-token claims can establish a product identity.
        phase = "validated_claims"
        claims = token.get("userinfo")
        if not token.get("id_token") or not claims or claims.get("iss") != settings.issuer:
            raise AuthenticationError()
        profile = None
        if settings.broker == "auth0":
            if claims.get("email_verified") is not True:
                raise AuthenticationError("email_verification_required", 403)
            try:
                profile = VerifiedIdentityProfile(email=claims.get("email"), email_verified=claims.get("email_verified"),
                                                  display_name=claims.get("name"))
            except ValueError:
                raise AuthenticationError("identity_profile_invalid", 403) from None
        phase = "identity_persistence"
        owner, session = await run_in_threadpool(identity.repository.establish_session, settings.issuer, claims.get("sub"), profile=profile)
        from app.product.api import _operational_runtime
        operational = _operational_runtime(request)
        if operational is not None:
            phase = "workspace_access"
            try:
                await run_in_threadpool(operational.ensure_owner, owner)
            except Exception:
                await run_in_threadpool(identity.repository.revoke_session, session)
                raise
        phase = "session_finalization"
        previous = request.cookies.get(SESSION_COOKIE)
        if previous:
            await run_in_threadpool(identity.repository.revoke_session, previous)
        request.scope.get("session", {}).clear()
        response = RedirectResponse("/documents", status_code=303, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        response.set_cookie(SESSION_COOKIE, session, max_age=28800, secure=True, httponly=True, samesite="lax", path="/")
        return response
    except AuthenticationError as exc:
        request.scope.get("session", {}).clear()
        return _callback_error(request, exc.status, exc.code, str(exc))
    except Exception as exc:
        request.scope.get("session", {}).clear()
        # Never log exception text/tracebacks, tokens, claims or callback inputs.
        logger.warning("OIDC callback failed phase=%s exception=%s", phase, type(exc).__name__)
        return _callback_error(request, 401, "sign_in_failed", "Sign-in could not be completed. Please try again.")


@auth_router.post("/logout")
async def logout(request: Request):
    try:
        identity = _identity(request)
        identity.check_origin(request, mutation=True)
        await run_in_threadpool(identity.repository.revoke_session, request.cookies.get(SESSION_COOKIE, ""))
        request.session.clear()
        response = Response(status_code=204, headers={"Cache-Control": "no-store"})
        response.delete_cookie(SESSION_COOKIE, secure=True, httponly=True, samesite="lax", path="/")
        return response
    except AuthenticationError as exc:
        return _error(exc.status, exc.code, str(exc))
    except Exception:
        return _error(503, "sign_out_unavailable", "Sign-out is temporarily unavailable. Please try again.")


@key_router.get("")
def list_keys(request: Request):
    try:
        identity = _identity(request)
        return {"schema_version": "2.0", "keys": identity.repository.list_keys(request.scope["product_owner"])}
    except AuthenticationError as exc:
        return _error(exc.status, exc.code, str(exc))


@key_router.post("", status_code=201)
def create_key(body: KeyCreate, request: Request):
    try:
        identity = _identity(request)
        return identity.repository.create_key(request.scope["product_owner"], body)
    except AuthenticationError as exc:
        return _error(exc.status, exc.code, str(exc))
    except ValueError:
        return _error(422, "invalid_key_configuration", "Choose a name, read/write scopes and an expiry between 1 and 365 days; at most 20 active keys are allowed.")


@key_router.delete("/{key_id}", status_code=204)
def revoke_key(key_id: UUID, request: Request):
    try:
        identity = _identity(request)
        identity.repository.revoke_key(request.scope["product_owner"], key_id)
        return Response(status_code=204)
    except AuthenticationError as exc:
        return _error(exc.status, exc.code, str(exc))
    except ResourceNotFound:
        return _error(404, "resource_not_found", "Resource not found.")


def configure_oidc(application, settings: OIDCSettings, database):
    from authlib.integrations.starlette_client import OAuth
    oauth = OAuth(cache=OAuthStateCache(database))
    oauth.register("identity", client_id=settings.client_id, client_secret=settings.client_secret,
                   server_metadata_url=settings.issuer.rstrip("/") + "/.well-known/openid-configuration",
                   client_kwargs={"scope": "openid email profile", "code_challenge_method": "S256", "timeout": 10})
    application.state.oidc_client = oauth.create_client("identity")
    application.state.oidc_settings = settings
    application.add_middleware(SessionMiddleware, secret_key=settings.session_secret,
                               session_cookie="__Host-taffybop_oauth", max_age=600,
                               same_site="lax", https_only=True)
