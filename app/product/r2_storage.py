"""Private, immutable R2 artifact bytes; ownership is checked by repositories.

Only the server configures a bucket/prefix. Keys contain generated UUIDs, never
upload names. There are no public URLs, ACL changes, bucket creation, multipart
uploads, automatic retries, or unbounded listing/deletion operations here.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime
import hashlib
import re
from typing import Any
from uuid import UUID

from app.product.storage import (
    ArtifactConflictError, ArtifactIntegrityError, ArtifactNotFoundError,
    ArtifactStorageError, StoredArtifact,
)


_ENDPOINT = re.compile(r"https://[0-9a-f]{32}\.r2\.cloudflarestorage\.com")
_BUCKET = re.compile(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]")
_PREFIX = re.compile(r"[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*")
_UNAVAILABLE = "remote artifact storage unavailable"


@dataclass(frozen=True)
class ArtifactPage:
    artifacts: tuple[StoredArtifact, ...]
    next_cursor: str | None


def _status(exc: Exception, status: int, codes: set[str]) -> bool:
    """Only explicit service responses establish a definite condition."""
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return False
    metadata, error = response.get("ResponseMetadata"), response.get("Error")
    return (isinstance(metadata, dict) and isinstance(error, dict)
            and metadata.get("HTTPStatusCode") == status and error.get("Code") in codes)


def _reject_redirect(*, response: Any, **_: Any) -> None:
    """S3's region redirector otherwise bypasses the normal retry limit."""
    if response is None:
        return
    http_response, parsed = response
    code = parsed.get("Error", {}).get("Code")
    if (http_response.status_code in {301, 302, 303, 307, 308, 400}
            or code in {"PermanentRedirect", "AuthorizationHeaderMalformed",
                        "IllegalLocationConstraintException"}):
        raise ArtifactStorageError(_UNAVAILABLE)


class R2ArtifactStore:
    """Write-once objects behind an explicitly configured R2 S3 client.

    An ambiguous PUT raises without retrying, deleting or assuming absence.
    Only a definite 412 is reconciled by reading and checking the entire object.
    The injected client is a trusted testing seam; normal construction uses
    explicit credentials, verified HTTPS and one SDK attempt per operation.
    """

    local_root = None

    def __init__(self, *, endpoint_url: str, bucket: str, prefix: str,
                 access_key_id: str, secret_access_key: str, client: Any = None):
        if not isinstance(endpoint_url, str) or _ENDPOINT.fullmatch(endpoint_url) is None:
            raise ValueError("R2 requires an HTTPS account endpoint")
        if not isinstance(bucket, str) or _BUCKET.fullmatch(bucket) is None:
            raise ValueError("R2 requires a valid private bucket name")
        if (not isinstance(prefix, str) or len(prefix) > 512
                or _PREFIX.fullmatch(prefix) is None):
            raise ValueError("R2 requires a dedicated nonempty artifact prefix")
        for value in (access_key_id, secret_access_key):
            if (not isinstance(value, str) or not value or len(value) > 4096
                    or any(character.isspace() or ord(character) < 32 for character in value)):
                raise ValueError("R2 requires explicit server credentials")
        self.endpoint_url = endpoint_url
        self.bucket = bucket
        self.prefix = prefix
        if client is None:
            try:
                import boto3
                from botocore.config import Config

                client = boto3.client(
                    "s3", endpoint_url=endpoint_url, region_name="auto",
                    aws_access_key_id=access_key_id,
                    aws_secret_access_key=secret_access_key,
                    config=Config(
                        signature_version="s3v4", connect_timeout=3, read_timeout=10,
                        retries={"mode": "standard", "total_max_attempts": 1},
                        s3={"addressing_style": "path"},
                        request_checksum_calculation="when_required",
                        response_checksum_validation="when_required",
                    ),
                )
                client.meta.events.register_first("needs-retry.s3", _reject_redirect)
            except Exception:
                raise ArtifactStorageError(_UNAVAILABLE) from None
        self._client = client

    def _key(self, artifact_id: UUID) -> str:
        if not isinstance(artifact_id, UUID):
            raise TypeError("artifact_id must be a UUID")
        return f"{self.prefix}/{artifact_id}"

    def check_ready(self) -> None:
        """Check access without creating resources or writing an object."""
        try:
            self._client.head_bucket(Bucket=self.bucket)
        except Exception:
            raise ArtifactStorageError(_UNAVAILABLE) from None

    def _object_missing(self, exc: Exception) -> bool:
        if _status(exc, 404, {"NoSuchKey"}):
            return True
        if _status(exc, 404, {"NotFound", "404"}):
            # Empty HEAD responses cannot distinguish a missing object from
            # a missing bucket. Confirm bucket access before reporting absence.
            self.check_ready()
            return True
        return False

    def put(self, artifact_id: UUID, data: bytes) -> None:
        key = self._key(artifact_id)
        if not isinstance(data, bytes):
            raise TypeError("artifact data must be bytes")
        try:
            self._client.put_object(
                Bucket=self.bucket, Key=key, Body=data, ContentLength=len(data),
                ContentType="application/octet-stream", IfNoneMatch="*",
            )
        except Exception as exc:
            if not _status(exc, 412, {"PreconditionFailed", "412"}):
                raise ArtifactStorageError(_UNAVAILABLE) from None
            try:
                self.get(artifact_id, sha256=hashlib.sha256(data).hexdigest(),
                         size_bytes=len(data))
            except ArtifactIntegrityError:
                raise ArtifactConflictError("artifact ID already contains different bytes") from None

    def get(self, artifact_id: UUID, *, sha256: str, size_bytes: int) -> bytes:
        key = self._key(artifact_id)
        if not isinstance(sha256, str) or re.fullmatch(r"[0-9a-f]{64}", sha256) is None:
            raise ValueError("sha256 must be a lowercase SHA-256 digest")
        if type(size_bytes) is not int or size_bytes < 0:
            raise ValueError("size_bytes must be a nonnegative integer")
        try:
            response = self._client.get_object(Bucket=self.bucket, Key=key)
        except Exception as exc:
            if self._object_missing(exc):
                raise ArtifactNotFoundError("artifact unavailable") from None
            raise ArtifactStorageError(_UNAVAILABLE) from None
        body = response.get("Body") if isinstance(response, dict) else None
        try:
            if body is None or not callable(getattr(body, "read", None)):
                raise ArtifactStorageError(_UNAVAILABLE)
            length = response.get("ContentLength")
            if type(length) is not int or length != size_bytes:
                raise ArtifactIntegrityError("artifact integrity check failed")
            data = body.read(size_bytes + 1)
            if (not isinstance(data, bytes) or len(data) != size_bytes
                    or hashlib.sha256(data).hexdigest() != sha256):
                raise ArtifactIntegrityError("artifact integrity check failed")
            return data
        except ArtifactStorageError:
            raise
        except Exception:
            raise ArtifactStorageError(_UNAVAILABLE) from None
        finally:
            if body is not None:
                try:
                    body.close()
                except Exception:
                    # Cleanup failure must not expose SDK details or replace an
                    # integrity failure. The bounded read has already finished.
                    pass

    def delete(self, artifact_id: UUID) -> bool:
        """Delete one known UUID after the repository's retention/locking checks.

        True means it existed at the HEAD check and DELETE was acknowledged;
        another authorized retention caller can race with this deletion.
        """
        key = self._key(artifact_id)
        try:
            self._client.head_object(Bucket=self.bucket, Key=key)
        except Exception as exc:
            if self._object_missing(exc):
                return False
            raise ArtifactStorageError(_UNAVAILABLE) from None
        try:
            self._client.delete_object(Bucket=self.bucket, Key=key)
        except Exception:
            raise ArtifactStorageError(_UNAVAILABLE) from None
        return True

    def list_artifacts(self, *, limit: int) -> tuple[StoredArtifact, ...]:
        """Legacy first-page scan. Keep its original clamping and SDK contract."""
        if type(limit) is not int or limit < 1:
            raise ValueError("artifact listing limit must be a positive integer")
        return self._listing(min(limit, 1000), paged=False).artifacts

    def list_artifacts_page(self, *, limit: int, cursor: str | None = None) -> ArtifactPage:
        """One explicit, namespace-bound service page. Never loop or delete here.

        Cursor values are internal scan positions, not authorization or an R2
        snapshot. A page of unrelated keys can be empty with a next cursor.
        """
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("artifact page size must be 1-1000")
        return self._listing(limit, paged=True, cursor=cursor)

    def _listing(self, maximum, *, paged, cursor=None):
        try:
            namespace = hashlib.sha256(f"{self.endpoint_url}/{self.bucket}/{self.prefix}".encode()).digest()
            params = dict(Bucket=self.bucket, Prefix=f"{self.prefix}/", MaxKeys=maximum)
            previous = None
            if cursor is not None:
                if not isinstance(cursor, str) or not 1 <= len(cursor) <= 8192:
                    raise ArtifactStorageError(_UNAVAILABLE)
                raw = base64.b64decode(cursor, altchars=b"-_", validate=True)
                if raw[:32] != namespace or base64.urlsafe_b64encode(raw).decode() != cursor:
                    raise ArtifactStorageError(_UNAVAILABLE)
                previous = raw[32:].decode("ascii")
                if not 1 <= len(previous) <= 4096 or not previous.isprintable():
                    raise ArtifactStorageError(_UNAVAILABLE)
                params["ContinuationToken"] = previous
            response = self._client.list_objects_v2(**params)
            contents = response.get("Contents", [])
            if not isinstance(contents, list) or len(contents) > maximum:
                raise ArtifactStorageError(_UNAVAILABLE)
            next_cursor = None
            if paged:
                truncated = response.get("IsTruncated")
                token = response.get("NextContinuationToken")
                if type(truncated) is not bool or (not truncated and token is not None):
                    raise ArtifactStorageError(_UNAVAILABLE)
                if truncated:
                    if (not contents or not isinstance(token, str) or not 1 <= len(token) <= 4096
                            or not token.isprintable() or token == previous):
                        raise ArtifactStorageError(_UNAVAILABLE)
                    next_cursor = base64.urlsafe_b64encode(namespace + token.encode("ascii")).decode()
            artifacts = []
            seen = set()
            for item in contents:
                key = item.get("Key")
                if paged:
                    if not isinstance(key, str) or not key.startswith(f"{self.prefix}/") or key in seen:
                        raise ArtifactStorageError(_UNAVAILABLE)
                    seen.add(key)
                if not isinstance(key, str) or not key.startswith(f"{self.prefix}/"):
                    continue
                name = key[len(self.prefix) + 1:]
                try:
                    artifact_id = UUID(name)
                except ValueError:
                    continue
                if str(artifact_id) != name:
                    continue
                modified = item.get("LastModified")
                if not isinstance(modified, datetime) or modified.utcoffset() is None:
                    raise ArtifactStorageError(_UNAVAILABLE)
                artifacts.append(StoredArtifact(artifact_id=artifact_id, modified_at=modified))
            return ArtifactPage(tuple(artifacts), next_cursor)
        except Exception:
            raise ArtifactStorageError(_UNAVAILABLE) from None
