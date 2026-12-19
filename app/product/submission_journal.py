"""Private durable receipts for accepted parse submissions, independent of Neon.

Receipts record responses actually received; they never authorize another POST.
No credential value or provider authorization header is stored. The exact source,
request configuration, owner and original claim/qualification are bound together.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import tempfile
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, StringConstraints, field_validator, model_validator

from app.product.contracts import Contract, ParseSettings
from app.services.llamaparse_client import STATUSES

MAX_RECEIPT_BYTES = 4 * 1024 * 1024
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class SubmissionJournalError(ValueError):
    def __init__(self):
        super().__init__("The accepted-submission receipt is missing, conflicting or unsafe.")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


class SubmissionBinding(Contract):
    job_id: UUID
    document_id: UUID
    owner_key: str
    claim_token: UUID
    qualification_id: UUID
    source_sha256: Digest
    source_size_bytes: Annotated[int, Field(strict=True, gt=0)]
    media_type: str
    display_name: str
    settings: ParseSettings
    credential_sha256: Digest
    account_reference: str
    request_sha256: Digest
    disable_cache: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("disable_cache", mode="before")
    @classmethod
    def explicit_cache_bypass(cls, value):
        if value is not None and value is not True:
            raise ValueError("Accepted cache bypass must be explicitly true")
        return value

    @model_validator(mode="after")
    def exact_request(self):
        request = {"source_sha256": self.source_sha256, "source_size_bytes": self.source_size_bytes,
                   "media_type": self.media_type, "display_name": self.display_name,
                   "settings": self.settings.model_dump(mode="json")}
        if self.disable_cache is True:
            request["disable_cache"] = True
        if sha256(canonical(request)).hexdigest() != self.request_sha256:
            raise SubmissionJournalError()
        return self


class SubmissionReceipt(Contract):
    version: Literal[1] = 1
    binding: SubmissionBinding
    provider_job_id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
    status: str
    received_at: AwareDatetime
    raw_sha256: Digest
    raw_base64: str

    @model_validator(mode="after")
    def accepted_response(self):
        try:
            raw = base64.b64decode(self.raw_base64, validate=True)
            value = json.loads(raw)
        except (ValueError, UnicodeError):
            raise SubmissionJournalError() from None
        if (not raw or len(raw) > MAX_RECEIPT_BYTES//2 or sha256(raw).hexdigest() != self.raw_sha256
                or not isinstance(value, dict) or value.get("id") != self.provider_job_id
                or value.get("status") != self.status or self.status not in STATUSES):
            raise SubmissionJournalError()
        return self


class SubmissionJournal:
    def __init__(self, root: Path):
        self.root = Path(root)
        if not self.root.is_absolute() or ".." in self.root.parts:
            raise SubmissionJournalError()

    def _directory(self, *, create=False):
        if create:
            self.root.mkdir(mode=0o700, parents=False, exist_ok=True)
        info = self.root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise SubmissionJournalError()
        return os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

    def read(self, job_id: UUID):
        job_id = UUID(str(job_id))
        try:
            directory = self._directory()
        except FileNotFoundError:
            return None
        try:
            try:
                fd = os.open(str(job_id)+".json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            except FileNotFoundError:
                return None
            except OSError:
                raise SubmissionJournalError() from None
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                        or info.st_nlink != 1):
                    raise SubmissionJournalError()
                with os.fdopen(fd, "rb", closefd=False) as stream:
                    raw = stream.read(MAX_RECEIPT_BYTES+1)
                if not raw or len(raw) > MAX_RECEIPT_BYTES:
                    raise SubmissionJournalError()
                value = json.loads(raw)
                if (not isinstance(value, dict) or set(value) != {"receipt", "sha256"}
                        or sha256(canonical(value["receipt"])).hexdigest() != value["sha256"]):
                    raise SubmissionJournalError()
                result = SubmissionReceipt.model_validate(value["receipt"])
                if result.binding.job_id != job_id:
                    raise SubmissionJournalError()
                return result
            except (OSError, ValueError, TypeError):
                raise SubmissionJournalError() from None
            finally:
                os.close(fd)
        finally:
            os.close(directory)

    def record(self, binding: SubmissionBinding, submission):
        if not isinstance(submission.raw, bytes):
            raise SubmissionJournalError()
        receipt = SubmissionReceipt(binding=binding, provider_job_id=submission.provider_job_id,
            status=submission.status, received_at=datetime.now(timezone.utc), raw_sha256=sha256(submission.raw).hexdigest(),
            raw_base64=base64.b64encode(submission.raw).decode("ascii"))
        payload = receipt.model_dump(mode="json")
        raw = canonical({"receipt": payload, "sha256": sha256(canonical(payload)).hexdigest()})
        if len(raw) > MAX_RECEIPT_BYTES:
            raise SubmissionJournalError()
        directory = self._directory(create=True)
        temporary = None
        try:
            existing = self.read(binding.job_id)
            if existing is not None:
                if (existing.binding != binding or existing.raw_sha256 != receipt.raw_sha256
                        or existing.provider_job_id != receipt.provider_job_id or existing.status != receipt.status):
                    raise SubmissionJournalError()
                return existing
            fd, temporary = tempfile.mkstemp(prefix=".accepted-", dir=self.root)
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw); stream.flush(); os.fsync(stream.fileno())
            os.link(temporary, str(binding.job_id)+".json", dst_dir_fd=directory, follow_symlinks=False)
            os.unlink(temporary); temporary = None
            os.fsync(directory)
            return receipt
        except (OSError, ValueError):
            raise SubmissionJournalError() from None
        finally:
            if temporary is not None:
                try: os.unlink(temporary)
                except FileNotFoundError: pass
            os.close(directory)
