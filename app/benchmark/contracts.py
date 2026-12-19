"""Versioned, content-addressed inputs for the standalone model comparison.

Validation establishes an immutable experiment shape, not permission to spend.
The runner separately binds an explicit authorization to the manifest hash.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath
from typing import Any

SCHEMA_VERSION = "taffybop-comparison/1"
STAGE_IDS = ("control_extract", "vision_parse", "parsed_extract")
_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,127}\Z")
_HASH = re.compile(r"[0-9a-f]{64}\Z")
MAX_FILE_BYTES = 64 * 1024 * 1024


class ContractError(ValueError):
    """A campaign or its hashed artifacts do not match the contract."""


def canonical_hash(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=False, allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def read_verified_bytes(base_dir: Path, ref: dict, *,
                        max_bytes: int = MAX_FILE_BYTES) -> bytes:
    if not isinstance(ref, dict):
        raise ContractError("file reference must be an object")
    path, expected = ref.get("path"), ref.get("sha256")
    if not isinstance(path, str) or not path or "\\" in path or "\x00" in path:
        raise ContractError("invalid relative artifact path")
    relative = PurePosixPath(path)
    if relative.is_absolute() or ".." in relative.parts or ":" in path:
        raise ContractError("artifact path must remain inside manifest directory")
    if not isinstance(expected, str) or not _HASH.fullmatch(expected):
        raise ContractError("invalid artifact SHA256")
    root = Path(base_dir).resolve(strict=True)
    target = (root / path).resolve(strict=True)
    if not target.is_relative_to(root) or not target.is_file():
        raise ContractError("artifact is not a file inside manifest directory")
    if target.stat().st_size > max_bytes:
        raise ContractError("artifact exceeds byte limit")
    # Read at most the declared limit, including when a file grows during reading.
    with target.open("rb") as handle:
        raw = handle.read(max_bytes + 1)
    if len(raw) > max_bytes or hashlib.sha256(raw).hexdigest() != expected:
        raise ContractError("artifact size or SHA256 mismatch")
    return raw


def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ContractError("duplicate JSON object key")
        result[key] = value
    return result


def read_verified_json(base_dir: Path, ref: dict, *,
                       max_bytes: int = 4 * 1024 * 1024) -> Any:
    raw = read_verified_bytes(base_dir, ref, max_bytes=max_bytes)
    try:
        value = json.loads(raw, object_pairs_hook=_unique_object,
                           parse_constant=lambda _: (_ for _ in ()).throw(
                               ContractError("non-finite JSON number")))
        canonical_hash(value)  # Reject overflow such as 1e999, too.
        return value
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ContractError("invalid artifact JSON") from exc


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ContractError(message)


def _int(value: Any, minimum: int, maximum: int) -> bool:
    return type(value) is int and minimum <= value <= maximum


def _money(value: Any, *, positive: bool = False) -> Decimal:
    try:
        _require(isinstance(value, str), "rates and budgets must be decimal strings")
        number = Decimal(value)
        _require(number.is_finite() and number >= 0 and
                 (not positive or number > 0), "invalid rate or budget")
        return number
    except InvalidOperation as exc:
        raise ContractError("invalid decimal") from exc


def validate_manifest(manifest: dict, base_dir: Path, *,
                      verify_files: bool = True) -> dict:
    """Validate a bounded experiment. Pending gold is allowed for preparation.

    Production dispatch additionally requires complete and reviewed oracles.
    Small fixture campaigns are valid; the public proposal pins its 12 cases.
    """
    _require(isinstance(manifest, dict), "manifest must be an object")
    _require(manifest.get("schema_version") == SCHEMA_VERSION, "unsupported manifest version")
    _require(isinstance(manifest.get("campaign_id"), str) and
             bool(_SLUG.fullmatch(manifest["campaign_id"])), "invalid campaign ID")
    created = manifest.get("created_at")
    try:
        dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
        _require(dt.utcoffset() is not None and dt.utcoffset().total_seconds() == 0,
                 "creation time must be UTC")
    except (AttributeError, TypeError, ValueError) as exc:
        raise ContractError("invalid creation time") from exc
    _require(_int(manifest.get("repetitions"), 1, 10), "invalid repetition count")
    _money(manifest.get("max_estimated_usd"), positive=True)
    models = manifest.get("models")
    _require(isinstance(models, list) and len(models) == 2, "two model definitions required")
    model_ids = set()
    providers = set()
    for model in models:
        _require(isinstance(model, dict), "invalid model")
        mid = model.get("id")
        _require(isinstance(mid, str) and bool(_SLUG.fullmatch(mid)) and mid not in model_ids,
                 "invalid or duplicate model ID")
        model_ids.add(mid)
        _require(model.get("provider") in ("gemini", "qwen"), "invalid provider")
        providers.add(model["provider"])
        _require(isinstance(model.get("model"), str) and bool(model["model"]), "missing model pin")
        for key in ("input_usd_per_million", "output_usd_per_million"):
            _money(model.get(key))
        _require(_int(model.get("output_reservation_extra_tokens"), 0, 1024),
                 "invalid output reservation margin")
        _require(isinstance(model.get("price_reference"), str) and
                 model["price_reference"].startswith("https://"), "missing price reference")
    _require(providers == {"gemini", "qwen"}, "expected Gemini and Qwen providers")
    stages = manifest.get("stages")
    _require(isinstance(stages, list) and len(stages) == 3, "three stages required")
    _require({s.get("id") for s in stages if isinstance(s, dict)} == set(STAGE_IDS),
             "invalid or duplicate stages")
    for stage in stages:
        _require(_int(stage.get("max_input_tokens"), 1, 64000), "invalid input token bound")
        _require(_int(stage.get("max_output_tokens"), 1, 16384), "invalid output token bound")
        _require(_int(stage.get("max_text_bytes"), 1, 160000), "invalid text byte bound")
    cases = manifest.get("cases")
    _require(isinstance(cases, list) and 1 <= len(cases) <= 100, "invalid case count")
    case_ids, parents = set(), set()
    for case in cases:
        _require(isinstance(case, dict), "invalid case")
        cid = case.get("id")
        _require(isinstance(cid, str) and bool(_SLUG.fullmatch(cid)) and cid not in case_ids,
                 "invalid or duplicate case ID")
        case_ids.add(cid)
        parent = case.get("parent_id")
        _require(isinstance(parent, str) and 1 <= len(parent) <= 200 and parent.isprintable() and parent not in parents,
                 "each case must have an independent parent document")
        parents.add(parent)
        _require(case.get("category") in ("financial_statement", "clinical_study"), "invalid category")
        _require(case.get("split") in ("development", "holdout"), "invalid split")
        _require(type(case.get("historical_exposure")) is bool, "missing exposure declaration")
        _require(not (case["historical_exposure"] and case["split"] == "holdout"),
                 "historically exposed document cannot be held out")
        _require(isinstance(case.get("rights_basis"), str) and bool(case["rights_basis"].strip()),
                 "missing source rights basis")
        _require(isinstance(case.get("source_url"), str) and case["source_url"].startswith("https://"),
                 "missing source URL")
        _require(case.get("gold_review_status") in ("pending", "agent_reviewed", "human_reviewed"),
                 "invalid gold review status")
        source_pages, images = case.get("source_pages"), case.get("page_images")
        _require(isinstance(source_pages, list) and 1 <= len(source_pages) <= 4 and
                 all(_int(p, 1, 10000) for p in source_pages) and
                 source_pages == sorted(set(source_pages)), "invalid source page sequence")
        _require(isinstance(images, list) and len(images) == len(source_pages), "page image count mismatch")
        for index, img in enumerate(images, start=1):
            _require(isinstance(img, dict) and type(img.get("page_number")) is int and
                     img["page_number"] == index and type(img.get("original_page_number")) is int and
                     img["original_page_number"] == source_pages[index - 1], "image page identity mismatch")
            _require(_int(img.get("width"), 1, 4096) and _int(img.get("height"), 1, 4096),
                     "invalid image dimensions")
            _require(img.get("media_type") in ("image/png", "image/jpeg"), "invalid image type")
        refs = [case.get(key) for key in ("source", "text", "extraction_schema", "oracle")] + images
        if verify_files:
            for ref in refs:
                read_verified_bytes(base_dir, ref)
            transcript = read_verified_json(base_dir, case["text"])
            pages = transcript.get("pages") if isinstance(transcript, dict) else None
            _require(isinstance(pages, list) and len(pages) == len(images), "text page count mismatch")
            for index, page in enumerate(pages, start=1):
                _require(isinstance(page, dict) and type(page.get("page_number")) is int and page["page_number"] == index and
                         isinstance(page.get("text"), str), "invalid independent text page")
            schema = read_verified_json(base_dir, case["extraction_schema"])
            _require(isinstance(schema, dict) and schema.get("type") == "object", "invalid extraction schema")
            oracle = read_verified_json(base_dir, case["oracle"])
            _require(isinstance(oracle, dict) and oracle.get("case_id") == cid and
                     oracle.get("schema_version") == "taffybop-comparison-oracle/1" and
                     oracle.get("coverage") == "selected_claims" and
                     type(oracle.get("complete_schema")) is bool, "invalid oracle identity or coverage")
    slots = len(cases) * len(models) * len(stages) * manifest["repetitions"]
    _require(type(manifest.get("max_attempts")) is int and manifest["max_attempts"] == slots,
             "attempt ceiling must equal exact planned slots")
    return manifest
