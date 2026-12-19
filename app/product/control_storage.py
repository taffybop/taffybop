"""Shared immutable control records for the Cloud Run API and worker.

Constructors never provision/import a
ledger. An operator must separately verify an exact import and publish its pinned
ready manifest LAST. The backend has no delete or overwrite method; its bucket
must also be excluded from object expiration and ordinary artifact cleanup.

Object permissions remain an operator boundary, not cryptographic WORM. A
checksum detects inconsistent bytes; it does not authenticate a malicious store.
All absence/error distinctions assume the configured service's strong read/list
consistency. Qualification on the real destination is still required.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
from types import MappingProxyType
from typing import Mapping, Protocol
from uuid import UUID

from app.product.r2_storage import R2ArtifactStore, _BUCKET, _ENDPOINT, _PREFIX, _status
from app.product.retention import DeletionRecord
from app.product.storage import ArtifactStorageError
from app.product.submission_journal import (
    MAX_RECEIPT_BYTES, SubmissionBinding, SubmissionReceipt, canonical,
)

MAX_RECORD_BYTES = 4096
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_IMPORT_OBJECTS = 10000
MAX_IMPORT_BYTES = 64 * 1024 * 1024
_DIGEST = re.compile(r"[0-9a-f]{64}")
_UNAVAILABLE = "Independent control storage is unavailable or inconsistent."


class ControlStorageError(ArtifactStorageError):
    def __init__(self):
        super().__init__(_UNAVAILABLE)


class ControlConflictError(ControlStorageError):
    """An immutable name already contains different bytes."""


def _digest(value):
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise ControlStorageError()
    return value


def _uuid(value):
    if not isinstance(value, str):
        raise ControlStorageError()
    try:
        identity = UUID(value)
    except ValueError:
        raise ControlStorageError() from None
    if str(identity) != value:
        raise ControlStorageError()
    return identity


def _object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ControlStorageError()
        value[key] = item
    return value


def _json(raw, maximum):
    if not isinstance(raw, bytes) or not 0 < len(raw) <= maximum:
        raise ControlStorageError()
    try:
        return json.loads(raw, object_pairs_hook=_object,
                          parse_constant=lambda _: (_ for _ in ()).throw(ControlStorageError()))
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise ControlStorageError() from None


def _namespace(value):
    if (not isinstance(value, dict) or set(value) != {"endpoint_url", "bucket", "prefix"}
            or not isinstance(value["endpoint_url"], str) or not _ENDPOINT.fullmatch(value["endpoint_url"])
            or not isinstance(value["bucket"], str) or not _BUCKET.fullmatch(value["bucket"])
            or not isinstance(value["prefix"], str) or len(value["prefix"]) > 512
            or not _PREFIX.fullmatch(value["prefix"])):
        raise ControlStorageError()
    return dict(value)


def _name(value):
    if value == "ready.json":
        return value
    if not isinstance(value, str) or "/" not in value:
        raise ControlStorageError()
    collection, name = value.split("/", 1)
    if collection not in {"revocations", "submissions"} or not name.endswith(".json"):
        raise ControlStorageError()
    _uuid(name[:-5])
    return value


def _maximum(name):
    return (MAX_MANIFEST_BYTES if name == "ready.json" else
            MAX_RECORD_BYTES if name.startswith("revocations/") else MAX_RECEIPT_BYTES)


@dataclass(frozen=True)
class ObjectPage:
    names: tuple[str, ...]
    next_cursor: str | None


class ImmutableControlStore(Protocol):
    """Trusted server adapter; reads return None only for verified absence.

    create is conditional. Its only retry reconciliation is exact byte equality
    after an explicit conflict response. An ambiguous write raises; it does not
    retry, delete, or imply that nothing was stored.
    """
    @property
    def namespace(self) -> dict: ...
    def read(self, name: str) -> bytes | None: ...
    def create(self, name: str, raw: bytes) -> None: ...
    def list_page(self, collection: str, *, limit: int, cursor: str | None = None) -> ObjectPage: ...


class R2ControlStore:
    """Separate immutable R2 namespace with explicit credentials and one attempt.

    artifact_* identifies the application's actual artifact namespace. Equal or
    overlapping prefixes in the same bucket/account are rejected. All calls are
    bounded; SDK error bodies and credential values are never exposed in errors.
    Injected clients are a trusted offline testing seam.
    """
    def __init__(self, *, endpoint_url, bucket, prefix, artifact_bucket, artifact_prefix,
                 access_key_id, secret_access_key, artifact_endpoint_url=None, client=None):
        self._namespace = _namespace(dict(endpoint_url=endpoint_url, bucket=bucket, prefix=prefix))
        artifact = _namespace(dict(endpoint_url=artifact_endpoint_url or endpoint_url,
                                   bucket=artifact_bucket, prefix=artifact_prefix))
        if ((artifact["endpoint_url"], artifact["bucket"]) == (endpoint_url, bucket)
                and (prefix == artifact["prefix"] or prefix.startswith(artifact["prefix"] + "/")
                     or artifact["prefix"].startswith(prefix + "/"))):
            raise ControlStorageError()
        try:
            # Reuse the existing explicit TLS, SDK timeout, single-attempt and
            # redirect-rejection setup; expose none of its artifact mutations.
            adapter = R2ArtifactStore(endpoint_url=endpoint_url, bucket=bucket, prefix=prefix,
                access_key_id=access_key_id, secret_access_key=secret_access_key, client=client)
        except Exception:
            raise ControlStorageError() from None
        self._client = adapter._client

    @property
    def namespace(self):
        return dict(self._namespace)

    def _key(self, name):
        return self._namespace["prefix"] + "/" + _name(name)

    def read(self, name):
        key, maximum = self._key(name), _maximum(name)
        try:
            response = self._client.get_object(Bucket=self._namespace["bucket"], Key=key)
        except Exception as exc:
            if _status(exc, 404, {"NoSuchKey", "NotFound", "404"}):
                try:
                    # Never confuse a missing/deauthorized bucket with absence.
                    self._client.head_bucket(Bucket=self._namespace["bucket"])
                except Exception:
                    raise ControlStorageError() from None
                return None
            raise ControlStorageError() from None
        body = response.get("Body") if isinstance(response, dict) else None
        try:
            length = response.get("ContentLength") if isinstance(response, dict) else None
            if type(length) is not int or not 0 < length <= maximum or body is None:
                raise ControlStorageError()
            raw = body.read(length + 1)
            if not isinstance(raw, bytes) or len(raw) != length:
                raise ControlStorageError()
            return raw
        except Exception:
            raise ControlStorageError() from None
        finally:
            if body is not None:
                try:
                    body.close()
                except Exception:
                    pass

    def create(self, name, raw):
        key = self._key(name)
        if not isinstance(raw, bytes) or not 0 < len(raw) <= _maximum(name):
            raise ControlStorageError()
        try:
            self._client.put_object(Bucket=self._namespace["bucket"], Key=key, Body=raw,
                ContentLength=len(raw), ContentType="application/octet-stream", IfNoneMatch="*")
        except Exception as exc:
            if not _status(exc, 412, {"PreconditionFailed", "412"}):
                raise ControlStorageError() from None
            existing = self.read(name)
            if existing is None:
                raise ControlStorageError()
            if existing != raw:
                raise ControlConflictError()

    def list_page(self, collection, *, limit, cursor=None):
        if collection not in {"revocations", "submissions"} or type(limit) is not int or not 1 <= limit <= 1000:
            raise ControlStorageError()
        previous_token = None
        namespace_sha256 = sha256(canonical(self._namespace)).hexdigest()
        if cursor is not None:
            try:
                if not isinstance(cursor, str) or not 0 < len(cursor) <= 8192:
                    raise ControlStorageError()
                value = _json(base64.b64decode(cursor, altchars=b"-_", validate=True), 6144)
                if (not isinstance(value, dict) or set(value) != {"namespace", "collection", "token"}
                        or value["namespace"] != namespace_sha256 or value["collection"] != collection
                        or not isinstance(value["token"], str) or not 0 < len(value["token"]) <= 4096
                        or not value["token"].isprintable()):
                    raise ControlStorageError()
                previous_token = value["token"]
            except (ValueError, TypeError, UnicodeError):
                raise ControlStorageError() from None
        prefix = self._namespace["prefix"] + "/" + collection + "/"
        parameters = dict(Bucket=self._namespace["bucket"], Prefix=prefix, MaxKeys=limit)
        if previous_token is not None:
            parameters["ContinuationToken"] = previous_token
        try:
            response = self._client.list_objects_v2(**parameters)
            if not isinstance(response, dict):
                raise ControlStorageError()
            contents, truncated = response.get("Contents", []), response.get("IsTruncated")
            if not isinstance(contents, list) or len(contents) > limit or type(truncated) is not bool:
                raise ControlStorageError()
            names = []
            for item in contents:
                key = item.get("Key") if isinstance(item, dict) else None
                if not isinstance(key, str) or not key.startswith(prefix):
                    raise ControlStorageError()
                name = _name(key[len(self._namespace["prefix"]) + 1:])
                if name in names:
                    raise ControlStorageError()
                names.append(name)
            token = response.get("NextContinuationToken")
            if truncated:
                if (not names or not isinstance(token, str) or not 0 < len(token) <= 4096
                        or not token.isprintable() or token == previous_token):
                    raise ControlStorageError()
            elif token is not None:
                raise ControlStorageError()
            next_cursor = (base64.urlsafe_b64encode(canonical(dict(namespace=namespace_sha256,
                collection=collection, token=token))).decode("ascii") if truncated else None)
            return ObjectPage(tuple(names), next_cursor)
        except Exception:
            raise ControlStorageError() from None


def _receipt(raw, identity):
    value = _json(raw, MAX_RECEIPT_BYTES)
    try:
        if (not isinstance(value, dict) or set(value) != {"receipt", "sha256"}
                or _digest(value["sha256"]) != sha256(canonical(value["receipt"])).hexdigest()):
            raise ControlStorageError()
        receipt = SubmissionReceipt.model_validate(value["receipt"])
        if receipt.binding.job_id != identity:
            raise ControlStorageError()
        return receipt
    except Exception:
        raise ControlStorageError() from None


def _revocation(raw, identity):
    value = _json(raw, MAX_RECORD_BYTES)
    try:
        if (not isinstance(value, dict) or set(value) != {"record", "sha256"}
                or _digest(value["sha256"]) != sha256(canonical(value["record"])).hexdigest()):
            raise ControlStorageError()
        record = DeletionRecord.model_validate(value["record"])
        if record.document_id != identity:
            raise ControlStorageError()
        return record
    except Exception:
        raise ControlStorageError() from None


def _manifest(raw):
    value = _json(raw, MAX_MANIFEST_BYTES)
    fields = {"version", "ledger_id", "namespace", "source_ledger_sha256", "source_handover_sha256", "objects"}
    if not isinstance(value, dict) or set(value) != fields or type(value["version"]) is not int or value["version"] != 1:
        raise ControlStorageError()
    _uuid(value["ledger_id"])
    _namespace(value["namespace"])
    _digest(value["source_ledger_sha256"])
    _digest(value["source_handover_sha256"])
    objects = value["objects"]
    if not isinstance(objects, dict) or len(objects) > MAX_IMPORT_OBJECTS:
        raise ControlStorageError()
    for name, digest in objects.items():
        if _name(name) == "ready.json":
            raise ControlStorageError()
        _digest(digest)
    return value


@dataclass(frozen=True)
class PreparedControlImport:
    """Offline bytes only. Publish objects, verify all, then publish ready last."""
    ledger_identity: UUID
    objects: Mapping[str, bytes] = field(repr=False)
    ready_bytes: bytes = field(repr=False)
    ready_manifest_sha256: str


def prepare_control_import(*, namespace, ledger_manifest: bytes,
                           receipts: Mapping[UUID, bytes], source_handover_sha256: str) -> PreparedControlImport:
    """Validate an exact LocalDeletionLedger export plus original receipt bytes.

    This pure preparer neither reads local paths nor makes remote calls. The
    handover hash binds external reviewed stop/import evidence; this function
    does not establish that a source worker is stopped. No epoch/fence is created.
    Receipt envelopes are retained byte-for-byte, including their original time.
    """
    namespace = _namespace(namespace)
    _digest(source_handover_sha256)
    value = _json(ledger_manifest, 32 * 1024 * 1024)
    try:
        if (not isinstance(value, dict) or set(value) != {"version", "sha256", "ledger_id", "records"}
                or type(value["version"]) is not int or value["version"] != 1
                or not isinstance(value["records"], list) or not isinstance(receipts, Mapping)
                or len(value["records"]) + len(receipts) > MAX_IMPORT_OBJECTS):
            raise ControlStorageError()
        identity = _uuid(value["ledger_id"])
        # LocalDeletionLedger.export_manifest uses JSON's default ASCII escaping,
        # unlike the legacy submission-journal canonical function.
        body = json.dumps({"ledger_id": value["ledger_id"], "records": value["records"]},
                          sort_keys=True, separators=(",", ":")).encode()
        if sha256(body).hexdigest() != _digest(value["sha256"]):
            raise ControlStorageError()
        objects = {}
        for item in value["records"]:
            record = DeletionRecord.model_validate(item)
            payload = record.model_dump(mode="json")
            name = f"revocations/{record.document_id}.json"
            if name in objects:
                raise ControlStorageError()
            objects[name] = canonical({"record": payload, "sha256": sha256(canonical(payload)).hexdigest()})
            _revocation(objects[name], record.document_id)
        total_bytes = sum(map(len, objects.values()))
        for job_id, raw in receipts.items():
            if not isinstance(job_id, UUID):
                raise ControlStorageError()
            if not isinstance(raw, bytes) or total_bytes + len(raw) > MAX_IMPORT_BYTES:
                raise ControlStorageError()
            total_bytes += len(raw)
            _receipt(raw, job_id)
            objects[f"submissions/{job_id}.json"] = raw
        if sum(map(len, objects.values())) > MAX_IMPORT_BYTES:
            raise ControlStorageError()
        ready = canonical(dict(version=1, ledger_id=str(identity), namespace=namespace,
            source_ledger_sha256=sha256(ledger_manifest).hexdigest(), source_handover_sha256=source_handover_sha256,
            objects={name: sha256(raw).hexdigest() for name, raw in sorted(objects.items())}))
        _manifest(ready)
        return PreparedControlImport(identity, MappingProxyType(objects), ready, sha256(ready).hexdigest())
    except Exception:
        raise ControlStorageError() from None


class _ReadyControl:
    def __init__(self, store: ImmutableControlStore, *, ledger_identity: UUID, ready_manifest_sha256: str):
        if not isinstance(ledger_identity, UUID):
            raise ControlStorageError()
        self.store, self.identity = store, ledger_identity
        self._namespace = _namespace(store.namespace)
        self.ready_manifest_sha256 = _digest(ready_manifest_sha256)

    def _ready(self):
        raw = self.store.read("ready.json")
        if raw is None or sha256(raw).hexdigest() != self.ready_manifest_sha256:
            raise ControlStorageError()
        value = _manifest(raw)
        if value["ledger_id"] != str(self.identity) or value["namespace"] != self._namespace:
            raise ControlStorageError()
        return value

    def require_ready(self):
        """Read the pinned marker every time; never create or cache an empty ledger.

        Marker validation is not a full remote inventory audit. Before activating
        an import, an operator must also run verify_import with an explicit bound.
        Individual reads always enforce the imported baseline digest/absence.
        """
        self._ready()

    def _read(self, name, ready):
        raw = self.store.read(name)
        expected = ready["objects"].get(name)
        if expected is not None and (raw is None or sha256(raw).hexdigest() != expected):
            raise ControlStorageError()
        return raw

    def verify_import(self, *, limit: int):
        """Explicit bounded GET audit of every baseline object; never repairs it."""
        if type(limit) is not int or not 0 <= limit <= MAX_IMPORT_OBJECTS:
            raise ControlStorageError()
        ready = self._ready()
        if len(ready["objects"]) > limit:
            raise ControlStorageError()
        for name in ready["objects"]:
            raw = self._read(name, ready)
            identity = _uuid(name.split("/", 1)[1][:-5])
            (_revocation if name.startswith("revocations/") else _receipt)(raw, identity)
        return {"ledger_identity": str(self.identity), "objects_verified": len(ready["objects"]),
                "ready_manifest_sha256": self.ready_manifest_sha256}


@dataclass(frozen=True)
class DeletionPage:
    records: tuple[DeletionRecord, ...]
    next_cursor: str | None


class RemoteDeletionLedger(_ReadyControl):
    """Shared revocations, independent of DB restore; no negative-result cache.

    records_page is one explicit bounded service page, not a transactionally
    consistent snapshot. Activation audits the pinned baseline separately; a
    stopped-source export must complete all pages and verify import inventory.
    """
    def get(self, document_id: UUID):
        if not isinstance(document_id, UUID):
            raise ControlStorageError()
        raw = self._read(f"revocations/{document_id}.json", self._ready())
        return _revocation(raw, document_id) if raw is not None else None

    def record(self, value: DeletionRecord):
        try:
            value = DeletionRecord.model_validate(value.model_dump())
        except Exception:
            raise ControlStorageError() from None
        existing = self.get(value.document_id)
        if existing is not None:
            if existing.owner_key != value.owner_key:
                raise ControlConflictError()
            return existing
        payload = value.model_dump(mode="json")
        raw = canonical({"record": payload, "sha256": sha256(canonical(payload)).hexdigest()})
        try:
            self.store.create(f"revocations/{value.document_id}.json", raw)
            return value
        except ControlConflictError:
            existing = self.get(value.document_id)
            if existing is not None and existing.owner_key == value.owner_key:
                return existing
            raise ControlConflictError() from None

    def records_page(self, *, limit: int, cursor: str | None = None):
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ControlStorageError()
        ready = self._ready()
        page = self.store.list_page("revocations", limit=limit, cursor=cursor)
        records = []
        for name in page.names:
            identity = _uuid(name.split("/", 1)[1][:-5])
            raw = self._read(name, ready)
            if raw is None:
                raise ControlStorageError()
            records.append(_revocation(raw, identity))
        return DeletionPage(tuple(records), page.next_cursor)

    def records(self, *, limit=100000):
        """Bounded maintenance scan. Validate all pages before replaying a tombstone."""
        if type(limit) is not int or not 1 <= limit <= 100000:
            raise ControlStorageError()
        baseline = {name for name in self._ready()["objects"] if name.startswith("revocations/")}
        records, cursors, cursor = {}, set(), None
        while True:
            page = self.records_page(limit=min(1000, limit - len(records)), cursor=cursor)
            for record in page.records:
                if record.document_id in records:
                    raise ControlStorageError()
                records[record.document_id] = record
                baseline.discard(f"revocations/{record.document_id}.json")
            cursor = page.next_cursor
            if cursor is None:
                if baseline:
                    raise ControlStorageError()
                return tuple(records.values())
            if not page.records or cursor in cursors or len(records) >= limit:
                raise ControlStorageError()
            cursors.add(cursor)


class RemoteSubmissionJournal(_ReadyControl):
    """Exact legacy receipt format, persisted before database acceptance.

    This stores responses actually received and never authorizes another POST.
    A cloud worker must still durably claim/issue a dispatch permit separately.
    """
    def read(self, job_id: UUID):
        if not isinstance(job_id, UUID):
            raise ControlStorageError()
        raw = self._read(f"submissions/{job_id}.json", self._ready())
        return _receipt(raw, job_id) if raw is not None else None

    @staticmethod
    def _same(existing, proposed):
        return (existing.binding == proposed.binding and existing.raw_sha256 == proposed.raw_sha256
                and existing.provider_job_id == proposed.provider_job_id and existing.status == proposed.status)

    def record(self, binding: SubmissionBinding, submission):
        try:
            binding = SubmissionBinding.model_validate(binding.model_dump())
            if not isinstance(submission.raw, bytes) or not 0 < len(submission.raw) <= MAX_RECEIPT_BYTES // 2:
                raise ControlStorageError()
            receipt = SubmissionReceipt(binding=binding, provider_job_id=submission.provider_job_id,
                status=submission.status, received_at=datetime.now(timezone.utc),
                raw_sha256=sha256(submission.raw).hexdigest(), raw_base64=base64.b64encode(submission.raw).decode("ascii"))
            payload = receipt.model_dump(mode="json")
            raw = canonical({"receipt": payload, "sha256": sha256(canonical(payload)).hexdigest()})
            _receipt(raw, binding.job_id)
        except Exception:
            raise ControlStorageError() from None
        existing = self.read(binding.job_id)
        if existing is not None:
            if not self._same(existing, receipt):
                raise ControlConflictError()
            return existing
        try:
            self.store.create(f"submissions/{binding.job_id}.json", raw)
            return receipt
        except ControlConflictError:
            existing = self.read(binding.job_id)
            if existing is not None and self._same(existing, receipt):
                return existing
            raise ControlConflictError() from None
