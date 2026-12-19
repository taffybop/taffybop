"""Private extraction transport composition with a durable, single-use dispatch.

The existing allowance bounds attempts/input characters/requested output tokens.
It is not a dollar bound. Registration requires a separately reviewed spending
decision in explicit authorization evidence; hashing evidence cannot verify its
truth. No credentials, real authorization or model are supplied by this module.
"""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import AwareDatetime, Field, StringConstraints, field_validator, model_validator
from psycopg.types.json import Jsonb

from app.product.contracts import Contract
from app.product.extraction_allowance import ExtractionAllowance, extraction_allowance_summary
from app.product.extraction_models import ExtractionSettings


class ExtractionTransportError(ValueError):
    def __init__(self):
        super().__init__("Extraction transport authority is missing, changed, expired or already consumed.")


def canonical_endpoint(value,endpoint_kind="remote_https"):
    if (not isinstance(value,str) or not value or not value.isascii() or not value.isprintable()
            or any(character.isspace() for character in value) or "\\" in value):
        raise ExtractionTransportError()
    value=value.rstrip("/")
    try:
        parsed=urlsplit(value);port=parsed.port
    except ValueError:
        raise ExtractionTransportError() from None
    permitted=(endpoint_kind=="remote_https" and parsed.scheme=="https" and bool(parsed.hostname)
               or endpoint_kind=="local_loopback" and parsed.scheme=="http" and parsed.hostname=="127.0.0.1"
               and port is not None and parsed.netloc==f"127.0.0.1:{port}")
    if (not permitted or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path.startswith("//") or any(segment in {".",".."} for segment in parsed.path.split("/"))
            or port is not None and not 1<=port<=65535):
        raise ExtractionTransportError()
    return value


Reference=Annotated[str,StringConstraints(strict=True,min_length=8,max_length=200)]
Digest=Annotated[str,StringConstraints(strict=True,pattern=r"^[0-9a-f]{64}$")]


class ExtractionTransportAuthorization(Contract):
    id: UUID
    allowance_id: UUID
    owner_key: Reference
    settings: ExtractionSettings
    endpoint_kind: Literal["local_loopback","remote_https"]="remote_https"
    base_url: Annotated[str,StringConstraints(strict=True,max_length=2048)]
    credential_sha256: Digest
    approved_at: AwareDatetime
    expires_at: AwareDatetime
    authorization_reference: Reference
    authorization_evidence_sha256: Digest
    limits_kind: Literal["finite-resource-envelope-not-a-monetary-bound"]="finite-resource-envelope-not-a-monetary-bound"

    @field_validator("base_url")
    @classmethod
    def endpoint(cls,value,info):return canonical_endpoint(value,info.data.get("endpoint_kind","remote_https"))

    @field_validator("owner_key","authorization_reference")
    @classmethod
    def printable(cls,value):
        if not value.strip() or not value.isprintable():raise ValueError("Invalid reference")
        return value

    @field_validator("approved_at","expires_at")
    @classmethod
    def utc(cls,value):return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def finite(self)->Self:
        if not timedelta(0)<self.expires_at-self.approved_at<=timedelta(days=7):
            raise ValueError("Transport authority must have a finite seven-day-or-shorter window")
        if self.endpoint_kind=="local_loopback" and self.credential_sha256!=sha256(b"").hexdigest():
            raise ValueError("Local inference must not transmit an API key")
        if self.endpoint_kind=="remote_https" and self.credential_sha256==sha256(b"").hexdigest():
            raise ValueError("Remote inference requires an app-specific credential")
        if self.settings.provider == "sarvam":
            expected = {"gemma4": "https://api.sarvam.ai/v2", "sarvam-105b": "https://api.sarvam.ai/v1"}
            if self.endpoint_kind != "remote_https" or self.base_url != expected.get(self.settings.model):
                raise ValueError("Sarvam extraction requires its pinned model endpoint")
        return self


def validated_authorization(value):
    return ExtractionTransportAuthorization.model_validate(value.model_dump(mode="json"))


def _manifest(value):
    payload=value.model_dump(mode="json")
    return payload,sha256(json.dumps(payload,sort_keys=True,separators=(",",":")).encode()).hexdigest()


def registered_transport(conn,value,*,require_unexpired=False):
    payload,digest=_manifest(value)
    row=conn.execute("SELECT * FROM product.extraction_transport_authorizations WHERE id=%s",(value.id,)).fetchone()
    if row is None or row["manifest_sha256"]!=digest or row["payload"]!=payload:raise ExtractionTransportError()
    stored=conn.execute("SELECT payload FROM product.extraction_allowances WHERE id=%s",(value.allowance_id,)).fetchone()
    if stored is None:raise ExtractionTransportError()
    allowance=ExtractionAllowance.model_validate(stored["payload"])
    if allowance.settings!=value.settings or value.expires_at>allowance.expires_at:raise ExtractionTransportError()
    if require_unexpired:
        now=conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
        if not value.approved_at<=now<value.expires_at:raise ExtractionTransportError()
    return allowance


def register_extraction_transport(database,value,*,authorization_evidence:bytes):
    value=validated_authorization(value)
    if (not isinstance(authorization_evidence,bytes) or not 1<=len(authorization_evidence)<=2*1024*1024
            or sha256(authorization_evidence).hexdigest()!=value.authorization_evidence_sha256):raise ExtractionTransportError()
    payload,digest=_manifest(value)
    with database.connect() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(729041,103)")
        conn.execute("SELECT pg_advisory_xact_lock(729041,107)")
        if conn.execute("SELECT 1 FROM product.extraction_transport_authorizations WHERE id=%s",(value.id,)).fetchone():
            registered_transport(conn,value);return
        now=conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
        stored=conn.execute("SELECT payload FROM product.extraction_allowances WHERE id=%s",(value.allowance_id,)).fetchone()
        if stored is None or not value.approved_at<=now<value.expires_at:raise ExtractionTransportError()
        allowance=ExtractionAllowance.model_validate(stored["payload"])
        if allowance.settings!=value.settings or value.expires_at>allowance.expires_at:raise ExtractionTransportError()
        if conn.execute("""SELECT 1 FROM product.extraction_transport_authorizations WHERE allowance_id=%s
            OR authorization_reference=%s OR authorization_evidence_sha256=%s""",
            (value.allowance_id,value.authorization_reference,value.authorization_evidence_sha256)).fetchone():raise ExtractionTransportError()
        rows=conn.execute("""SELECT e.id FROM product.extractions e JOIN product.documents d ON d.id=e.document_id
            WHERE e.id=ANY(%s) AND e.owner_key=%s AND e.payload->>'status'='queued'
            AND e.payload->'settings'=%s AND d.state='active' AND (d.expires_at IS NULL OR d.expires_at>clock_timestamp())
            AND EXISTS(SELECT 1 FROM product.extraction_credit_reservations c WHERE c.run_id=e.id)
            AND NOT EXISTS(SELECT 1 FROM product.extraction_allowance_reservations r WHERE r.run_id=e.id)""",
            (list(allowance.run_ids),value.owner_key,Jsonb(value.settings.model_dump(mode="json")))).fetchall()
        if len(rows)!=len(allowance.run_ids):raise ExtractionTransportError()
        conn.execute("""INSERT INTO product.extraction_transport_authorizations
            (id,allowance_id,owner_key,authorization_reference,authorization_evidence_sha256,manifest_sha256,payload)
            VALUES(%s,%s,%s,%s,%s,%s,%s)""",(value.id,value.allowance_id,value.owner_key,value.authorization_reference,
                value.authorization_evidence_sha256,digest,Jsonb(payload)))


def extraction_transport_summary(database,value):
    value=validated_authorization(value)
    with database.connect() as conn:
        allowance=registered_transport(conn,value)
        row=conn.execute("SELECT count(*) AS attempts FROM product.extraction_transport_dispatches WHERE authorization_id=%s",(value.id,)).fetchone()
        now=conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
    return {"authorization_id":str(value.id),"dispatch_intents":row["attempts"],"unexpired":now<value.expires_at,
            "monetary_bound_established":False,"limits_kind":value.limits_kind,
            "allowance":extraction_allowance_summary(database,allowance)}


def request_fingerprint(request):
    return sha256(json.dumps(request,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()


_ISSUER=object()


class _DispatchPermit:
    def __init__(self,issuer,value,request_sha256,lease_until,*,mock_only=False):
        if issuer is not _ISSUER:raise ExtractionTransportError()
        self._value,self._request_sha256,self._lease_until=value,request_sha256,lease_until
        self._consumed=False;self._lock=Lock()
        self._mock_only=mock_only

    def consume(self,configuration,request,*,transport=None):
        with self._lock:
            import httpx
            now=datetime.now(timezone.utc)
            if (self._consumed or now>=min(self._value.expires_at,self._lease_until)
                    or self._mock_only and not isinstance(transport,httpx.MockTransport)
                    or configuration.settings!=self._value.settings or configuration.base_url!=self._value.base_url
                    or configuration.endpoint_kind!=self._value.endpoint_kind
                    or sha256(configuration.api_key.encode()).hexdigest()!=self._value.credential_sha256
                    or request_fingerprint(request)!=self._request_sha256):raise ExtractionTransportError()
            self._consumed=True


def issue_dispatch(repository,claim,value,request,*,synthetic_for_mock=False):
    """Commit irreversible dispatch intent before handing a one-use permit out."""
    value=validated_authorization(value)
    fingerprint=request_fingerprint(request)
    with repository.database.connect() as conn:
        row=repository._claim_row(conn,claim)
        registered_transport(conn,value,require_unexpired=True)
        if row["owner_key"]!=value.owner_key or claim.run.settings!=value.settings:raise ExtractionTransportError()
        repository.product._document(conn,claim.owner,row["document_id"],lock=True)
        from app.product.contracts import ParseResult
        from app.product.templates import TemplateRepository
        from app.product.extraction_provider import build_request
        source=conn.execute("SELECT payload FROM product.parse_results WHERE id=%s",(row["parse_result_id"],)).fetchone()
        from app.product.discovery_repository import input_schema
        schema=input_schema(conn,row)
        expected=build_request(ParseResult.model_validate(source["payload"]),schema,claim.run.settings)
        if request_fingerprint(expected)!=fingerprint:raise ExtractionTransportError()
        if conn.execute("SELECT 1 FROM product.extraction_transport_dispatches WHERE run_id=%s",(claim.run.id,)).fetchone():raise ExtractionTransportError()
        lease_until=row["lease_until"]
        if value.settings.provider == "sarvam":
            from app.product.extraction_provider_budget import reserve_provider_dispatch
            budget_expiry=reserve_provider_dispatch(conn,value,claim,request,fingerprint,synthetic_for_mock=synthetic_for_mock)
            lease_until=min(lease_until,budget_expiry)
        conn.execute("""INSERT INTO product.extraction_transport_dispatches(run_id,authorization_id,claim_token,request_sha256)
            VALUES(%s,%s,%s,%s)""",(claim.run.id,value.id,claim.token,fingerprint))
    return _DispatchPermit(_ISSUER,value,fingerprint,lease_until,mock_only=synthetic_for_mock)


def qualified_configuration(value,environ=None):
    """Only app-specific configuration is read; never fall back to ambient keys."""
    from app.product.extraction_provider import ExtractionConfiguration
    values=os.environ if environ is None else environ
    kind=values.get("TAFFYBOP_EXTRACTION_ENDPOINT_KIND","remote_https")
    if (kind!=value.endpoint_kind or canonical_endpoint(values.get("TAFFYBOP_EXTRACTION_BASE_URL",""),kind)!=value.base_url
            or values.get("TAFFYBOP_EXTRACTION_MODEL","").strip()!=value.settings.model):raise ExtractionTransportError()
    key_name = "TAFFYBOP_SARVAM_API_KEY" if value.settings.provider == "sarvam" else "TAFFYBOP_EXTRACTION_API_KEY"
    key=values.get(key_name,"").strip()
    if (kind=="remote_https" and not key or kind=="local_loopback" and key
            or sha256(key.encode()).hexdigest()!=value.credential_sha256):raise ExtractionTransportError()
    configuration = ExtractionConfiguration(settings=value.settings,base_url=value.base_url,api_key=key,enabled=True,
                                           endpoint_kind=kind,disabled_reason="")
    if value.settings.provider == "sarvam":
        from app.product.extraction_provider import ExtractionProviderError
        from app.product.sarvam_extraction import validate_configuration
        try:
            validate_configuration(configuration)
        except ExtractionProviderError:
            raise ExtractionTransportError() from None
    return configuration


async def run_qualified_extraction(database,storage_root,ledger_root,value,*,transport=None,environ=None):
    """Private one-attempt composition; no retry or implicit registration."""
    def local_product():
        from app.product.repository import ProductRepository
        from app.product.retention import LocalDeletionLedger
        from app.product.storage_configuration import create_artifact_store
        storage,ledger=Path(storage_root),Path(ledger_root)
        if not storage.is_absolute() or not ledger.is_absolute() or ".." in storage.parts or ".." in ledger.parts:
            raise ExtractionTransportError()
        return ProductRepository(database,create_artifact_store(storage),enforce_customer_quotas=True,
            enforce_resource_limits=True,deletion_ledger=LocalDeletionLedger(ledger))
    return await _run_qualified_extraction(database,value,product_factory=local_product,transport=transport,environ=environ)


async def _run_qualified_extraction(database,value,*,product_factory,transport=None,environ=None,assert_ownership=None):
    """Use the same durable claim, one-use permit and budget for both storage modes."""
    import httpx
    from app.product.extraction_provider import JSONChatExtractionProvider,build_request
    from app.product.extraction_repository import ExtractionRepository,StaleExtractionClaim
    from app.product.extraction_worker import ExtractionWorker
    value=validated_authorization(value)
    if transport is not None and not isinstance(transport,(httpx.MockTransport,httpx.AsyncHTTPTransport)):raise ExtractionTransportError()
    synthetic_for_mock=isinstance(transport,httpx.MockTransport)
    with database.connect() as conn:
        allowance=registered_transport(conn,value,require_unexpired=True)
        if value.settings.provider == "sarvam":
            from app.product.extraction_provider_budget import provider_budget_ready
            if not provider_budget_ready(conn,value,synthetic_for_mock=synthetic_for_mock):return None
    configuration=qualified_configuration(value,environ)
    product=product_factory()
    repository=ExtractionRepository(product,allowance=allowance,qualification=value)
    class BudgetedProvider(JSONChatExtractionProvider):
        async def extract(self,parsed,schema,settings):
            if assert_ownership is not None:
                assert_ownership()
            observation=await super().extract(parsed,schema,settings)
            from app.product.extraction_provider_budget import validate_reserved_observation
            return validate_reserved_observation(database,value,self.run_id,observation)
    # This factory is called by the worker only after its durable claim and
    # source checks. Production callers cannot attach a bool to bypass a permit.
    def compose(claim,parsed,schema):
        if assert_ownership is not None:
            assert_ownership()
        request=build_request(parsed,schema,claim.run.settings)
        from app.product.extraction_provider_budget import ExtractionProviderBudgetError
        try:
            permit=issue_dispatch(repository,claim,value,request,synthetic_for_mock=synthetic_for_mock)
        except ExtractionProviderBudgetError as exc:
            from app.product.extraction_provider import ExtractionProviderError
            raise ExtractionProviderError(exc.code) from None  # No dispatch permit was issued.
        provider_type=BudgetedProvider if value.settings.provider=="sarvam" else JSONChatExtractionProvider
        provider=provider_type(configuration,transport=transport,dispatch_permit=permit)
        provider.run_id=claim.run.id
        return provider
    try:
        if assert_ownership is not None:
            assert_ownership()
        return await ExtractionWorker(repository,None,provider_factory=compose).tick()
    except StaleExtractionClaim:
        return None  # Expired claims become uncertain; never redispatch.
    finally:
        if value.settings.provider == "sarvam":
            from app.product.extraction_provider_budget import settle_provider_budget
            with database.connect() as conn:settle_provider_budget(conn,value)
