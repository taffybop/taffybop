"""OIDC via Authlib, with opaque revocable sessions and scoped API keys.

Provider credentials and tokens never enter the browser session. Email is not
an account key. Every credential lookup is scoped by a server-derived identity.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
from pathlib import Path
import re
import secrets
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.requests import Request

from app.product.database import Database
from app.product.repository import ResourceNotFound, _owner

SESSION_COOKIE = "__Host-taffybop_session"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


class AuthenticationError(ValueError):
    def __init__(self, code="authentication_required", status=401):
        self.code, self.status = code, status
        message = ("Verify your email with your sign-in provider, then sign in again."
                   if code == "email_verification_required" else
                   "Sign in to access this resource." if status == 401 else "This request is not permitted.")
        super().__init__(message)


class AuthConfigurationError(ValueError):
    def __init__(self):
        super().__init__("Configure explicit HTTPS OIDC identity, session security, database, and private storage.")


def _digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def _https(value: str, *, origin=False) -> str:
    try:
        url = urlsplit(value)
        if (url.scheme != "https" or not url.hostname or url.username or url.password
                or url.query or url.fragment or url.port == 0 or "\\" in value
                or any(char.isspace() or ord(char) < 32 for char in value)
                or (origin and url.path)):
            raise ValueError()
    except ValueError:
        raise AuthConfigurationError() from None
    return value


@dataclass(frozen=True)
class OIDCSettings:
    origin: str
    issuer: str
    client_id: str
    client_secret: str
    session_secret: str
    database_url: str
    artifact_root: Path
    deletion_ledger_root: Path
    broker: str = "generic"
    google_connection: str | None = None
    email_connection: str | None = None

    def __post_init__(self):
        connections = (self.google_connection, self.email_connection)
        if (self.broker not in {"generic", "auth0"}
                or any(value is not None and (not isinstance(value, str)
                    or re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value) is None) for value in connections)
                or self.broker == "generic" and any(connections)
                or self.google_connection is not None and self.google_connection == self.email_connection):
            raise AuthConfigurationError()

    def entry_parameters(self, entry: str) -> dict:
        """Only fixed server routes select configured managed-broker hints."""
        if entry == "default":
            return {}
        if self.broker != "auth0":
            raise AuthenticationError("sign_in_unavailable", 503)
        if entry == "google" and self.google_connection:
            return {"connection": self.google_connection}
        if entry in {"email", "email_signup"} and self.email_connection:
            return {"connection": self.email_connection, **({"screen_hint": "signup"} if entry == "email_signup" else {})}
        raise AuthenticationError("sign_in_unavailable", 503)

    @classmethod
    def from_env(cls, environ=None):
        env = os.environ if environ is None else environ
        origin = _https(env.get("TAFFYBOP_PUBLIC_ORIGIN", ""), origin=True)
        issuer = _https(env.get("TAFFYBOP_OIDC_ISSUER", ""))
        client = env.get("TAFFYBOP_OIDC_CLIENT_ID", "")
        secret = env.get("TAFFYBOP_OIDC_CLIENT_SECRET", "")
        session = env.get("TAFFYBOP_SESSION_SECRET", "")
        dsn = env.get("TAFFYBOP_DATABASE_URL", "")
        root = Path(env.get("TAFFYBOP_ARTIFACT_ROOT", ""))
        ledger = Path(env.get("TAFFYBOP_DELETION_LEDGER_ROOT", ""))
        if (not client or not secret or len(session) < 32 or not dsn
                or not root.is_absolute() or ".." in root.parts
                or not ledger.is_absolute() or ".." in ledger.parts
                or ledger == root or ledger.is_relative_to(root) or root.is_relative_to(ledger)
                or env.get("TAFFYBOP_RUNTIME_PROFILE") != "disabled"
                or env.get("PARSER_LATENCY_PREWARM_ENABLED", "false").lower() == "true"):
            raise AuthConfigurationError()
        return cls(origin, issuer, client, secret, session, dsn, root, ledger,
                   broker=env.get("TAFFYBOP_OIDC_BROKER", "generic"),
                   google_connection=env.get("TAFFYBOP_OIDC_GOOGLE_CONNECTION") or None,
                   email_connection=env.get("TAFFYBOP_OIDC_EMAIL_CONNECTION") or None)


class VerifiedIdentityProfile(BaseModel):
    """Bounded display data from verified ID-token claims; never an owner key."""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    email: str = Field(min_length=3, max_length=254)
    email_verified: Literal[True]
    display_name: str | None = Field(default=None, min_length=1, max_length=200)

    @field_validator("email_verified", mode="before")
    @classmethod
    def strictly_verified(cls, value):
        if value is not True:
            raise ValueError("Verified email is required")
        return value

    @field_validator("email")
    @classmethod
    def bounded_email(cls, value):
        # The trusted issuer verifies the address. We bound its display/storage
        # shape without normalizing it or treating it as an identity key.
        if value.count("@") != 1 or any(not part for part in value.split("@")) or any(
                character.isspace() or not character.isprintable() for character in value):
            raise ValueError("Invalid verified email")
        return value

    @field_validator("display_name")
    @classmethod
    def bounded_name(cls, value):
        if value is not None and (not value.strip() or any(not character.isprintable() for character in value)):
            raise ValueError("Invalid display name")
        return value


class KeyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=80)
    scopes: list[str] = Field(min_length=1, max_length=2)
    expires_in_days: int = Field(default=30, ge=1, le=365)


class IdentityRepository:
    def __init__(self, database: Database):
        self.database = database

    def admit_login(self, peer: str):
        """Bound unauthenticated state allocation across API processes."""
        with self.database.connect() as conn:
            # Fixed ten-minute UTC windows; no client headers choose the peer.
            window = conn.execute("SELECT to_timestamp(floor(extract(epoch FROM clock_timestamp())/600)*600) AS start").fetchone()["start"]
            conn.execute("DELETE FROM product.auth_rate_windows WHERE window_start<clock_timestamp()-interval '20 minutes'")
            for bucket, limit in (("login-global",1000), ("login-peer:" + _digest(peer),20)):
                row = conn.execute("""INSERT INTO product.auth_rate_windows(bucket,window_start,attempts)
                    VALUES (%s,%s,1) ON CONFLICT(bucket,window_start) DO UPDATE
                    SET attempts=auth_rate_windows.attempts+1 WHERE auth_rate_windows.attempts<%s
                    RETURNING attempts""", (bucket,window,limit)).fetchone()
                if row is None:
                    raise AuthenticationError("sign_in_rate_limited", 429)

    def establish_session(self, issuer: str, subject: str, *, lifetime_seconds=28800,
                          profile: VerifiedIdentityProfile | None = None):
        if (not isinstance(subject, str) or not 1 <= len(subject) <= 255
                or any(ord(c) < 32 for c in subject) or not issuer
                or type(lifetime_seconds) is not int or not 60 <= lifetime_seconds <= 28800):
            raise AuthenticationError()
        if profile is not None:
            profile = VerifiedIdentityProfile.model_validate(profile.model_dump())
        token = secrets.token_urlsafe(32)
        expires = datetime.now(timezone.utc) + timedelta(seconds=lifetime_seconds)
        with self.database.connect() as conn:
            # Serialize first login/profile updates for this exact issuer and
            # subject. An existing mapping wins over any derived default owner.
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (_digest(issuer + "\0" + subject),))
            row = conn.execute("SELECT owner_key FROM product.identities WHERE issuer=%s AND subject=%s FOR UPDATE", (issuer,subject)).fetchone()
            owner = row["owner_key"] if row else "oidc:" + _digest(issuer + "\0" + subject)
            if row is None:
                conn.execute("INSERT INTO product.owners(owner_key) VALUES (%s) ON CONFLICT DO NOTHING", (owner,))
                conn.execute("INSERT INTO product.identities(owner_key,issuer,subject) VALUES (%s,%s,%s)", (owner,issuer,subject))
            if profile is not None:
                conn.execute("""INSERT INTO product.identity_profiles(owner_key,email,email_verified,display_name)
                    VALUES (%s,%s,true,%s) ON CONFLICT(owner_key) DO UPDATE
                    SET email=EXCLUDED.email,display_name=EXCLUDED.display_name,updated_at=clock_timestamp()""",
                    (owner,profile.email,profile.display_name))
            conn.execute("INSERT INTO product.sessions(token_hash,owner_key,expires_at) VALUES (%s,%s,%s)", (_digest(token),owner,expires))
        return owner, token

    def profile(self, owner: str):
        with self.database.connect() as conn:
            row = conn.execute("SELECT email,email_verified,display_name FROM product.identity_profiles WHERE owner_key=%s",
                               (_owner(owner),)).fetchone()
        return dict(row) if row else None

    def session_owner(self, token: str) -> str:
        if not isinstance(token, str) or not 40 <= len(token) <= 128:
            raise AuthenticationError()
        with self.database.connect() as conn:
            row = conn.execute("SELECT owner_key FROM product.sessions WHERE token_hash=%s AND revoked_at IS NULL AND expires_at>clock_timestamp()", (_digest(token),)).fetchone()
        if row is None:
            raise AuthenticationError()
        return row["owner_key"]

    def revoke_session(self, token: str):
        with self.database.connect() as conn:
            conn.execute("UPDATE product.sessions SET revoked_at=clock_timestamp() WHERE token_hash=%s AND revoked_at IS NULL", (_digest(token),))

    def create_key(self, owner: str, request: KeyCreate):
        owner = _owner(owner)
        if (len(set(request.scopes)) != len(request.scopes)
                or not set(request.scopes) <= {"read", "write"}
                or not request.name.strip() or any(not c.isprintable() for c in request.name)):
            raise ValueError("Invalid key configuration")
        token = "tb_" + secrets.token_urlsafe(32)
        identity = uuid4()
        with self.database.connect() as conn:
            conn.execute("SELECT owner_key FROM product.owners WHERE owner_key=%s FOR UPDATE", (owner,))
            count = conn.execute("SELECT count(*) AS n FROM product.api_keys WHERE owner_key=%s AND revoked_at IS NULL AND expires_at>clock_timestamp()", (owner,)).fetchone()["n"]
            if count >= 20:
                raise ValueError("Revoke an existing API key before creating another")
            conn.execute("""INSERT INTO product.api_keys(id,owner_key,name,token_hash,prefix,scopes,expires_at)
                VALUES (%s,%s,%s,%s,%s,%s,clock_timestamp()+(%s*interval '1 day'))""",
                (identity,owner,request.name,_digest(token),token[:10],request.scopes,request.expires_in_days))
        return {"id": str(identity), "token": token, "prefix": token[:10], "scopes": request.scopes,
                "notice": "Copy this key now. It is shown only once."}

    def key_principal(self, token: str, *, write: bool = False) -> tuple[str, frozenset[str]]:
        if not token.startswith("tb_") or not 43 <= len(token) <= 128:
            raise AuthenticationError()
        with self.database.connect() as conn:
            row = conn.execute("SELECT owner_key,scopes FROM product.api_keys WHERE token_hash=%s AND revoked_at IS NULL AND expires_at>clock_timestamp()", (_digest(token),)).fetchone()
        if row is None:
            raise AuthenticationError()
        if ("write" if write else "read") not in row["scopes"]:
            raise AuthenticationError("insufficient_scope", 403)
        return row["owner_key"], frozenset(row["scopes"])

    def key_owner(self, token: str, *, write: bool = False) -> str:
        return self.key_principal(token, write=write)[0]

    def list_keys(self, owner):
        with self.database.connect() as conn:
            rows = conn.execute("""SELECT id,name,prefix,scopes,created_at,expires_at,revoked_at
                FROM product.api_keys WHERE owner_key=%s
                ORDER BY (revoked_at IS NULL AND expires_at>clock_timestamp()) DESC,created_at DESC,id DESC LIMIT 100""", (_owner(owner),)).fetchall()
        return [{k: (v.isoformat() if isinstance(v, datetime) else str(v) if isinstance(v, UUID) else v) for k,v in row.items()} for row in rows]

    def revoke_key(self, owner, identity):
        with self.database.connect() as conn:
            row = conn.execute("UPDATE product.api_keys SET revoked_at=COALESCE(revoked_at,clock_timestamp()) WHERE id=%s AND owner_key=%s RETURNING id", (identity,_owner(owner))).fetchone()
            if row is None:
                raise ResourceNotFound()


@dataclass(frozen=True)
class SessionIdentity:
    repository: IdentityRepository
    origin: str

    def check_origin(self, request: Request, *, mutation=False, allow_navigation=False):
        expected = urlsplit(self.origin)
        if (len(request.headers.getlist("host")) != 1
                or request.headers["host"] != expected.netloc
                or request.url.scheme != "https"
                or len(request.headers.getlist("origin")) > 1):
            raise AuthenticationError("origin_rejected", 403)
        origin = request.headers.get("origin")
        if origin is not None and origin != self.origin:
            raise AuthenticationError("origin_rejected", 403)
        if mutation and origin != self.origin:
            raise AuthenticationError("origin_rejected", 403)
        if not allow_navigation and request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
            raise AuthenticationError("origin_rejected", 403)

    def authorize(self, request: Request) -> str:
        authorization = request.headers.get("authorization")
        if len(request.headers.getlist("authorization")) > 1:
            raise AuthenticationError()
        write = request.method not in SAFE_METHODS
        self.check_origin(request, mutation=write and authorization is None)
        if authorization is not None:
            if not authorization.startswith("Bearer ") or request.url.path.startswith("/v2/api-keys"):
                raise AuthenticationError("session_required", 403)
            owner, scopes = self.repository.key_principal(authorization[7:], write=write)
            request.scope["product_auth_kind"] = "api_key"
            request.scope["product_scopes"] = scopes
            return owner
        owner = self.repository.session_owner(request.cookies.get(SESSION_COOKIE, ""))
        request.scope["product_auth_kind"] = "session"
        return owner


class OAuthStateCache:
    """Authlib server-side state, consumed atomically once and time bounded."""
    def __init__(self, database):
        self.database = database

    async def get(self, key):
        from starlette.concurrency import run_in_threadpool
        def consume():
            with self.database.connect() as conn:
                row = conn.execute("DELETE FROM product.oauth_states WHERE key_hash=%s AND expires_at>clock_timestamp() RETURNING value", (_digest(str(key)),)).fetchone()
                return row["value"] if row else None
        return await run_in_threadpool(consume)

    async def set(self, key, value, expires):
        from starlette.concurrency import run_in_threadpool
        def save():
            with self.database.connect() as conn:
                conn.execute("DELETE FROM product.oauth_states WHERE expires_at<=clock_timestamp()")
                conn.execute("INSERT INTO product.oauth_states(key_hash,value,expires_at) VALUES (%s,%s,clock_timestamp()+interval '10 minutes') ON CONFLICT (key_hash) DO NOTHING", (_digest(str(key)),value))
        await run_in_threadpool(save)

    async def delete(self, key):
        from starlette.concurrency import run_in_threadpool
        def remove():
            with self.database.connect() as conn:
                conn.execute("DELETE FROM product.oauth_states WHERE key_hash=%s", (_digest(str(key)),))
        await run_in_threadpool(remove)
