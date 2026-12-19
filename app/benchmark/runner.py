"""Private, finite comparison ledger; no automatic provider dispatch.

Planning is offline. A separately registered spending decision binds one frozen
campaign, private ledger location, endpoints and app-specific credentials.
Every possible dispatch consumes its reservation permanently before the POST.
Unknown submissions stop further dispatch and are never retried on restart.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

import httpx

from app.benchmark.contracts import validate_manifest, ContractError

from app.benchmark.providers import (
    BenchmarkProviderError, build_request, canonical_bytes, canonical_endpoint,
    canonical_hash, decode_response, money, read_verified_file, reserved_cost,
    strict_json, validate_model, validate_stage,
)


AUTHORIZATION_VERSION = "taffybop-comparison-authorization/1"
ACCEPTED_POLICY = "finite-application-reservation-not-provider-invoice-guarantee/v1"
KEY_NAMES = {"gemini": "TAFFYBOP_GEMINI_API_KEY", "qwen": "TAFFYBOP_QWEN_API_KEY"}
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class BenchmarkRunnerError(ValueError):
    pass


def attempt_id_for(campaign_sha256, case_id, model_id, stage, repeat_index):
    return canonical_hash({"campaign_sha256": campaign_sha256, "case_id": case_id,
                           "model_id": model_id, "stage": stage, "repeat_index": repeat_index})


def _utc():
    return datetime.now(timezone.utc)


def _stamp():
    return _utc().isoformat()


def execution_policy_sha256():
    """Bind the exact local request, accounting and validation implementation."""
    from app.benchmark import contracts, providers
    from app.product import extraction_provider
    files = [Path(__file__), Path(contracts.__file__), Path(providers.__file__),
             Path(extraction_provider.__file__)]
    return canonical_hash({path.name: sha256(path.read_bytes()).hexdigest() for path in files})


def _date(value):
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None:
            raise ValueError()
        return result.astimezone(timezone.utc)
    except (ValueError, TypeError, AttributeError):
        raise BenchmarkRunnerError("invalid_authorization_time") from None


def _private_directory(path):
    path = Path(path).absolute()
    if path.is_symlink():
        raise BenchmarkRunnerError("private_directory_required")
    if not path.exists():
        path.mkdir(parents=True, mode=0o700)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise BenchmarkRunnerError("private_directory_required")
    return path.resolve(strict=True)


def _write_once(path: Path, raw: bytes):
    """No replace, no symlink following; make bytes durable before DB receipt."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        if path.is_symlink() or not path.is_file() or path.read_bytes() != raw:
            raise BenchmarkRunnerError("immutable_file_conflict") from None
        return
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException:
        # A partial write is never reused or overwritten; its slot remains
        # unknown and needs operator examination rather than another POST.
        raise


class ComparisonRunner:
    def __init__(self, campaign, manifest_dir, ledger_root):
        self.campaign = deepcopy(campaign)
        self.campaign_sha256 = canonical_hash(self.campaign)
        self.execution_policy_sha256 = execution_policy_sha256()
        self.manifest_dir = Path(manifest_dir).resolve(strict=True)
        self._validate_campaign()
        self.root = _private_directory(ledger_root)
        self.raw_root = _private_directory(self.root / "raw")
        self.database_path = self.root / "comparison.sqlite3"
        if self.database_path.exists():
            info = self.database_path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise BenchmarkRunnerError("private_ledger_required")
        else:
            fd = os.open(self.database_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
        with self._connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS attempts(
                    attempt_id TEXT PRIMARY KEY, payload TEXT NOT NULL,
                    reserved_usd TEXT NOT NULL, dispatched INTEGER NOT NULL CHECK(dispatched IN (0,1)));
                CREATE TRIGGER IF NOT EXISTS metadata_no_change BEFORE UPDATE ON metadata
                    WHEN OLD.key IN ('campaign','authorization','ledger_identity','execution_policy')
                    BEGIN SELECT RAISE(ABORT, 'immutable metadata'); END;
                CREATE TRIGGER IF NOT EXISTS metadata_no_delete BEFORE DELETE ON metadata
                    BEGIN SELECT RAISE(ABORT, 'immutable metadata'); END;
                CREATE TRIGGER IF NOT EXISTS attempts_no_delete BEFORE DELETE ON attempts
                    BEGIN SELECT RAISE(ABORT, 'immutable attempt'); END;
                CREATE TRIGGER IF NOT EXISTS attempts_budget_immutable BEFORE UPDATE ON attempts
                    WHEN NEW.attempt_id != OLD.attempt_id OR NEW.reserved_usd != OLD.reserved_usd
                         OR NEW.dispatched != OLD.dispatched
                    BEGIN SELECT RAISE(ABORT, 'immutable reservation'); END;
            """)
            conn.execute("BEGIN IMMEDIATE")
            existing = self._meta(conn, "campaign")
            serialized = canonical_bytes(self.campaign).decode()
            if existing is None:
                conn.execute("INSERT INTO metadata VALUES('campaign',?)", (serialized,))
                conn.execute("INSERT INTO metadata VALUES('ledger_identity',?)", (str(self.root),))
                conn.execute("INSERT INTO metadata VALUES('execution_policy',?)", (self.execution_policy_sha256,))
            elif existing != serialized or self._meta(conn, "ledger_identity") != str(self.root):
                raise BenchmarkRunnerError("ledger_campaign_mismatch")
            elif self._meta(conn, "execution_policy") != self.execution_policy_sha256:
                raise BenchmarkRunnerError("execution_policy_changed")
            conn.commit()
        _write_once(self.root / "campaign.json", canonical_bytes(self.campaign))

    def _validate_campaign(self):
        campaign = self.campaign
        try:
            validate_manifest(campaign, self.manifest_dir, verify_files=False)
        except ContractError as error:
            raise BenchmarkRunnerError("invalid_campaign: " + str(error)) from None
        if (campaign.get("schema_version") != "taffybop-comparison/1"
                or not isinstance(campaign.get("campaign_id"), str)
                or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,99}", campaign["campaign_id"])
                or type(campaign.get("repetitions")) is not int or not 1 <= campaign["repetitions"] <= 3):
            raise BenchmarkRunnerError("invalid_campaign")
        models, stages, cases = (campaign.get(k) for k in ("models", "stages", "cases"))
        if (not isinstance(models, list) or len(models) != 2
                or not isinstance(stages, list) or len(stages) != 3
                or not isinstance(cases, list) or not 1 <= len(cases) <= 20):
            raise BenchmarkRunnerError("invalid_campaign")
        for kind, rows in (("model", models), ("stage", stages), ("case", cases)):
            ids = [row.get("id") if isinstance(row, dict) else None for row in rows]
            if (any(not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,99}", value)
                    for value in ids) or len(set(ids)) != len(ids)):
                raise BenchmarkRunnerError("invalid_" + kind + "_ids")
        for model in models:
            validate_model(model)
        if {m["provider"] for m in models} != {"gemini", "qwen"}:
            raise BenchmarkRunnerError("invalid_model_pair")
        for stage in stages:
            validate_stage(stage)
        if {s["id"] for s in stages} != {"control_extract", "vision_parse", "parsed_extract"}:
            raise BenchmarkRunnerError("invalid_stage_set")
        expected = len(cases) * len(models) * len(stages) * campaign["repetitions"]
        if type(campaign.get("max_attempts")) is not int or campaign["max_attempts"] != expected:
            raise BenchmarkRunnerError("invalid_attempt_limit")
        if money(campaign.get("max_estimated_usd")) < self._planned_cost():
            raise BenchmarkRunnerError("campaign_budget_below_reservations")

    def _planned_cost(self):
        count = len(self.campaign["cases"]) * self.campaign["repetitions"]
        return sum((reserved_cost(m, s) * count for m in self.campaign["models"]
                    for s in self.campaign["stages"]), Decimal(0))

    @contextmanager
    def _connect(self):
        if self.database_path.is_symlink():
            raise BenchmarkRunnerError("private_ledger_required")
        conn = sqlite3.connect(self.database_path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _meta(conn, key):
        row = conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def plan(self):
        """No credentials, account calls or model inference; prices are estimates."""
        count = len(self.campaign["cases"]) * self.campaign["repetitions"]
        rows = [{"model_id": model["id"], "stage": stage["id"], "attempts": count,
                 "per_attempt_reserved_usd": str(reserved_cost(model, stage)),
                 "reserved_usd": str(reserved_cost(model, stage) * count)}
                for model in self.campaign["models"] for stage in self.campaign["stages"]]
        return {"campaign_sha256": self.campaign_sha256, "max_attempts": self.campaign["max_attempts"],
                "execution_policy_sha256": self.execution_policy_sha256,
                "max_reserved_usd": str(self._planned_cost()), "models_and_stages": rows,
                "approved_for_live": False, "provider_invoice_guarantee": False,
                "note": "Offline plan; input limits must pass request construction. No spending approval is implied."}

    def _check_frozen(self, conn):
        if (execution_policy_sha256() != self.execution_policy_sha256
                or self._meta(conn, "execution_policy") != self.execution_policy_sha256):
            raise BenchmarkRunnerError("execution_policy_changed")
        if (canonical_hash(self.campaign) != self.campaign_sha256
                or self._meta(conn, "campaign") != canonical_bytes(self.campaign).decode()
                or self._meta(conn, "ledger_identity") != str(self.root)
                or (self.root / "campaign.json").is_symlink()
                or (self.root / "campaign.json").read_bytes() != canonical_bytes(self.campaign)):
            raise BenchmarkRunnerError("campaign_changed")

    def _validate_authorization(self, authorization, evidence=None):
        fields = {"schema_version", "campaign_sha256", "execution_policy_sha256", "ledger_path", "authorization_reference",
                  "authorization_evidence_sha256", "approved_at", "expires_at", "max_attempts",
                  "max_estimated_usd", "bindings", "evidence_kind", "accepted_policy"}
        if not isinstance(authorization, dict) or set(authorization) != fields:
            raise BenchmarkRunnerError("invalid_authorization")
        auth = deepcopy(authorization)
        if (auth["schema_version"] != AUTHORIZATION_VERSION or auth["campaign_sha256"] != self.campaign_sha256
                or auth["execution_policy_sha256"] != self.execution_policy_sha256
                or auth["ledger_path"] != str(self.root) or auth["accepted_policy"] != ACCEPTED_POLICY
                or auth["evidence_kind"] not in {"live", "simulation"}
                or type(auth["max_attempts"]) is not int or auth["max_attempts"] != self.campaign["max_attempts"]
                or money(auth["max_estimated_usd"]) != money(self.campaign["max_estimated_usd"])
                or not isinstance(auth["authorization_reference"], str)
                or not 8 <= len(auth["authorization_reference"]) <= 200
                or not auth["authorization_reference"].isprintable()
                or not isinstance(auth["authorization_evidence_sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", auth["authorization_evidence_sha256"])):
            raise BenchmarkRunnerError("invalid_authorization")
        start, end = _date(auth["approved_at"]), _date(auth["expires_at"])
        if not start <= _utc() < end or not timedelta(0) < end - start <= timedelta(days=7):
            raise BenchmarkRunnerError("authorization_expired_or_future")
        bindings = auth["bindings"]
        if not isinstance(bindings, list) or len(bindings) != len(self.campaign["models"]):
            raise BenchmarkRunnerError("invalid_bindings")
        if len({b.get("model_id") for b in bindings if isinstance(b, dict)}) != len(bindings):
            raise BenchmarkRunnerError("invalid_bindings")
        for model in self.campaign["models"]:
            binding = next((b for b in bindings if isinstance(b, dict) and b.get("model_id") == model["id"]), None)
            if (binding is None or set(binding) != {"model_id", "base_url", "credential_sha256", "credential_env"}
                    or binding["credential_env"] != KEY_NAMES[model["provider"]]
                    or not isinstance(binding["credential_sha256"], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", binding["credential_sha256"])
                    or binding["credential_sha256"] == sha256(b"").hexdigest()
                    or canonical_endpoint(model["provider"], binding["base_url"]) != binding["base_url"]):
                raise BenchmarkRunnerError("invalid_bindings")
        if evidence is not None and (not isinstance(evidence, bytes) or not 1 <= len(evidence) <= 2 * 1024 * 1024
                or sha256(evidence).hexdigest() != auth["authorization_evidence_sha256"]):
            raise BenchmarkRunnerError("authorization_evidence_mismatch")
        return auth

    def _verify_case(self, case):
        for key in ("source", "text", "extraction_schema", "oracle"):
            read_verified_file(self.manifest_dir, case[key], maximum=128 * 1024 * 1024)
        for image in case["page_images"]:
            read_verified_file(self.manifest_dir, image)

    def register_authorization(self, authorization, *, evidence: bytes):
        """Explicit registration records a decision; a hash cannot prove its truth."""
        auth = self._validate_authorization(authorization, evidence)
        try:
            validate_manifest(self.campaign, self.manifest_dir, verify_files=True)
        except ContractError as error:
            raise BenchmarkRunnerError("invalid_campaign: " + str(error)) from None
        for case in self.campaign["cases"]:
            self._verify_case(case)
            oracle = strict_json(read_verified_file(self.manifest_dir, case["oracle"]))
            if auth["evidence_kind"] == "live" and (case["gold_review_status"] not in {"agent_reviewed", "human_reviewed"}
                    or oracle.get("complete_schema") is not True):
                raise BenchmarkRunnerError("reviewed_complete_gold_required")
            for model in self.campaign["models"]:
                for stage in self.campaign["stages"]:
                    if stage["id"] != "parsed_extract":
                        build_request(self.campaign, case, model, stage, 0, self.manifest_dir)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._check_frozen(conn)
            existing = self._meta(conn, "authorization")
            encoded = canonical_bytes(auth).decode()
            if existing is not None and existing != encoded:
                raise BenchmarkRunnerError("authorization_cannot_change_or_replenish")
            _write_once(self.root / "authorization-evidence.txt", evidence)
            _write_once(self.root / "authorization.json", canonical_bytes(auth))
            if existing is None:
                conn.execute("INSERT INTO metadata VALUES('authorization',?)", (encoded,))
            conn.commit()
        return {"registered": True, "campaign_sha256": self.campaign_sha256,
                "evidence_kind": auth["evidence_kind"], "provider_invoice_guarantee": False}

    def _authorization(self, conn):
        self._check_frozen(conn)
        value = self._meta(conn, "authorization")
        if value is None:
            raise BenchmarkRunnerError("authorization_required")
        auth = self._validate_authorization(strict_json(value.encode()))
        auth_file, evidence_file = self.root / "authorization.json", self.root / "authorization-evidence.txt"
        if (auth_file.is_symlink() or evidence_file.is_symlink()
                or auth_file.read_bytes() != canonical_bytes(auth)
                or sha256(evidence_file.read_bytes()).hexdigest() != auth["authorization_evidence_sha256"]):
            raise BenchmarkRunnerError("authorization_changed")
        return auth

    def _slot(self, case_id, model_id, stage_id, repeat_index):
        def select(rows, value):
            result = next((row for row in rows if row["id"] == value), None)
            if result is None:
                raise BenchmarkRunnerError("slot_outside_campaign")
            return result
        if type(repeat_index) is not int or not 0 <= repeat_index < self.campaign["repetitions"]:
            raise BenchmarkRunnerError("slot_outside_campaign")
        return (select(self.campaign["cases"], case_id), select(self.campaign["models"], model_id),
                select(self.campaign["stages"], stage_id))

    def _base_attempt(self, case_id, model_id, stage, repeat_index, evidence_kind):
        return {"attempt_id": attempt_id_for(self.campaign_sha256, case_id, model_id, stage, repeat_index),
                "case_id": case_id, "model_id": model_id, "stage": stage, "repeat_index": repeat_index,
                "status": "unknown", "evidence_kind": evidence_kind, "request_sha256": None,
                "input_sha256": None, "output": None, "latency_ms": None, "input_tokens": None,
                "output_tokens": None, "estimated_usd": None, "observed_usd": None,
                "cost_evidence_ref": None}

    @staticmethod
    def _attempt(conn, attempt_id):
        row = conn.execute("SELECT payload FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        return strict_json(row["payload"].encode()) if row else None

    def _insert_blocked(self, conn, attempt, code):
        attempt.update(status="blocked", error_code=code, finished_at=_stamp())
        conn.execute("INSERT INTO attempts VALUES(?,?,?,0)",
                     (attempt["attempt_id"], canonical_bytes(attempt).decode(), "0"))
        conn.commit()
        return deepcopy(attempt)

    async def run_slot(self, case_id, model_id, stage, repeat_index, *, environ=None, transport=None):
        """One exact slot. MockTransport requires separately marked simulation."""
        case, model, limits = self._slot(case_id, model_id, stage, repeat_index)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            auth = self._authorization(conn)  # before environment/credentials
            attempt = self._base_attempt(case_id, model_id, stage, repeat_index, auth["evidence_kind"])
            if self._attempt(conn, attempt["attempt_id"]) is not None:
                raise BenchmarkRunnerError("slot_already_consumed")
            if self._meta(conn, "halted_reason") is not None:
                raise BenchmarkRunnerError("campaign_halted")
            parent_output = None
            if stage == "parsed_extract":
                parent_id = attempt_id_for(self.campaign_sha256, case_id, model_id, "vision_parse", repeat_index)
                attempt["parent_attempt_id"] = parent_id
                parent = self._attempt(conn, parent_id)
                if parent is None or parent["status"] != "completed" or parent.get("output") is None:
                    return self._insert_blocked(conn, attempt, "parent_parse_unavailable")
                if parent["evidence_kind"] != auth["evidence_kind"]:
                    raise BenchmarkRunnerError("parent_evidence_mismatch")
                parent_output = parent["output"]
            existing = conn.execute("SELECT payload FROM attempts WHERE dispatched=1").fetchall()
            if any(strict_json(row["payload"].encode())["status"] == "unknown" for row in existing):
                raise BenchmarkRunnerError("uncertain_dispatch_retains_capacity")
            try:
                self._verify_case(case)
                prepared = build_request(self.campaign, case, model, limits, repeat_index,
                                         self.manifest_dir, parent_output=parent_output)
            except BenchmarkProviderError as error:
                return self._insert_blocked(conn, attempt, str(error))
            if (auth["evidence_kind"] == "simulation" and not isinstance(transport, httpx.MockTransport)
                    or auth["evidence_kind"] == "live" and transport is not None):
                raise BenchmarkRunnerError("transport_evidence_mismatch")
            binding = next(b for b in auth["bindings"] if b["model_id"] == model_id)
            values = os.environ if environ is None else environ
            key = values.get(binding["credential_env"], "")
            if (not isinstance(key, str) or not key or not key.isascii() or not key.isprintable()
                    or sha256(key.encode()).hexdigest() != binding["credential_sha256"]):
                raise BenchmarkRunnerError("credential_binding_mismatch")
            reserved = Decimal(prepared.reserved_usd)
            totals = conn.execute("SELECT reserved_usd,dispatched FROM attempts").fetchall()
            if (sum(r["dispatched"] for r in totals) + 1 > auth["max_attempts"]
                    or sum((Decimal(r["reserved_usd"]) for r in totals), Decimal(0)) + reserved > money(auth["max_estimated_usd"])):
                raise BenchmarkRunnerError("finite_budget_exhausted")
            attempt.update(request_sha256=prepared.request_sha256, input_sha256=prepared.input_sha256,
                           started_at=_stamp(), error_code="dispatch_intent_unresolved")
            conn.execute("INSERT INTO attempts VALUES(?,?,?,1)",
                         (attempt["attempt_id"], canonical_bytes(attempt).decode(), str(reserved)))
            conn.commit()  # irreversible reservation and intent before network

        began = time.monotonic()
        chunks, response_status, length = [], None, 0
        result = {"status": "unknown", "output": None, "error_code": "submission_unknown",
                  "input_tokens": None, "output_tokens": None, "provider_model": None}
        try:
            headers = {"Content-Type": "application/json"}
            headers["x-goog-api-key" if model["provider"] == "gemini" else "Authorization"] = (
                key if model["provider"] == "gemini" else "Bearer " + key)
            async with asyncio.timeout(210):
                async with httpx.AsyncClient(transport=transport, timeout=180, follow_redirects=False,
                                             trust_env=False, limits=httpx.Limits(max_connections=1)) as client:
                    async with client.stream(prepared.method, binding["base_url"] + prepared.url_path,
                                             headers=headers, content=canonical_bytes(prepared.body)) as response:
                        response_status = response.status_code
                        async for chunk in response.aiter_bytes():
                            length += len(chunk)
                            if length > MAX_RESPONSE_BYTES:
                                result["error_code"] = "response_limit"
                                raise BenchmarkRunnerError("response_limit")
                            chunks.append(chunk)
            result = decode_response(prepared, b"".join(chunks), response_status)
        except (httpx.HTTPError, TimeoutError, BenchmarkRunnerError):
            pass  # intent remains consumed; no retry or refund
        except asyncio.CancelledError:
            # Persist cancellation as uncertain before propagating it.
            self._finish(attempt, model, limits, result, b"".join(chunks), began)
            raise
        return self._finish(attempt, model, limits, result, b"".join(chunks), began)

    def _finish(self, attempt, model, limits, result, raw, began):
        attempt.update(result, finished_at=_stamp(), latency_ms=round((time.monotonic() - began) * 1000, 3))
        if raw:
            target = self.raw_root / (attempt["attempt_id"] + ".raw")
            _write_once(target, raw)
            attempt.update(raw_sha256=sha256(raw).hexdigest(), raw_path="raw/" + target.name)
        observed_input, observed_output = result.get("input_tokens"), result.get("output_tokens")
        if observed_input is not None and observed_output is not None:
            attempt["estimated_usd"] = str((Decimal(observed_input) * money(model["input_usd_per_million"])
                                           + Decimal(observed_output) * money(model["output_usd_per_million"])) / 1_000_000)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self._attempt(conn, attempt["attempt_id"])
            if current is None or current.get("error_code") != "dispatch_intent_unresolved":
                raise BenchmarkRunnerError("attempt_already_finalized")
            conn.execute("UPDATE attempts SET payload=? WHERE attempt_id=?",
                         (canonical_bytes(attempt).decode(), attempt["attempt_id"]))
            if ((observed_input is not None and observed_input > limits["max_input_tokens"])
                    or (observed_output is not None and observed_output > limits["max_output_tokens"]
                        + model["output_reservation_extra_tokens"])):
                conn.execute("INSERT OR IGNORE INTO metadata VALUES('halted_reason','usage_exceeds_reservation')")
            conn.commit()
        return deepcopy(attempt)

    def observations(self):
        with self._connect() as conn:
            self._check_frozen(conn)
            rows = conn.execute("SELECT payload FROM attempts ORDER BY attempt_id").fetchall()
        return {"schema_version": "taffybop-comparison-observations/1", "campaign_sha256": self.campaign_sha256,
                "attempts": [strict_json(row["payload"].encode()) for row in rows]}

    def summary(self):
        with self._connect() as conn:
            self._check_frozen(conn)
            rows = conn.execute("SELECT payload,reserved_usd,dispatched FROM attempts").fetchall()
            halted = self._meta(conn, "halted_reason")
        return {"campaign_sha256": self.campaign_sha256, "planned_attempts": self.campaign["max_attempts"],
                "recorded_slots": len(rows), "dispatch_intents": sum(row["dispatched"] for row in rows),
                "reserved_usd": str(sum((Decimal(row["reserved_usd"]) for row in rows), Decimal(0))),
                "unknown_attempts": sum(strict_json(row["payload"].encode())["status"] == "unknown" for row in rows),
                "halted_reason": halted, "observed_usd": None, "provider_invoice_guarantee": False}
