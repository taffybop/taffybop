"""Offline, paired scoring of the three-stage document benchmark.

No provider calls, product records, approvals, or billing observations are
created here. Missing slots remain in the denominator. Original model outputs
are scored without best-of-repeat selection or reviewer corrections.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from pathlib import Path
import re
import unicodedata

from app.product.extraction_validation import InvalidExtraction, validate_values
from app.product.templates import validate_schema


STAGES = ("control_extract", "vision_parse", "parsed_extract")
CATEGORIES = {"financial_statement", "clinical_study"}
TYPES = {"string", "date", "integer", "decimal", "number", "boolean"}
HASH = re.compile(r"^[0-9a-f]{64}$")
MISSING = object()
BLOCKED_CODES = {
    "parent_parse_unavailable", "invalid_parent_parse", "input_reservation_exceeded", "request_byte_limit",
    "invalid_source_pages", "invalid_json", "invalid_file_reference", "symlink_file_reference", "file_limit",
    "source_unavailable", "file_hash_mismatch", "invalid_rate", "unsupported_provider", "unreviewed_model_or_price",
    "invalid_stage_limits", "invalid_endpoint", "slot_outside_campaign", "page_limit", "invalid_image_reference",
    "image_metadata_mismatch", "image_pixel_limit", "invalid_image", "unexpected_parent",
}


class ScoringError(ValueError):
    """Input custody or comparison identities are inconsistent."""


def canonical_hash(value):
    try:
        return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    except (ValueError, TypeError, RecursionError) as error:
        raise ScoringError("Campaign inputs must be finite JSON values") from error


def _text(value):
    return " ".join(unicodedata.normalize("NFC", value).split())


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ScoringError("A finite nonnegative measurement is required")
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise ScoringError("A finite nonnegative measurement is required") from None
    if not result.is_finite():
        raise ScoringError("A finite nonnegative measurement is required")
    return result


def _measurement(value):
    if value is None:
        return None
    result = _number(value)
    if result < 0:
        raise ScoringError("Measurements cannot be negative")
    return result


def _ratio(passed, total):
    return {"passed": passed, "total": total, "rate": passed / total if total else None}


def _distribution(values):
    known = sorted(_measurement(value) for value in values if value is not None)
    count = len(known)
    return {"known": count, "unknown": len(values) - count,
            "known_sum": str(sum(known)) if count else None,
            "p50": str(known[count // 2] if count % 2 else (known[count // 2 - 1] + known[count // 2]) / 2) if count else None,
            "p95": str(known[max(0, (count * 95 + 99) // 100 - 1)]) if count else None,
            "p95_method": "nearest_rank_on_known_measurements"}


def _read_ref(base_dir, reference):
    if not isinstance(reference, dict) or not HASH.fullmatch(str(reference.get("sha256", ""))):
        raise ScoringError("A hashed corpus reference is required")
    path = Path(reference.get("path", ""))
    if not path.parts or path.is_absolute() or ".." in path.parts:
        raise ScoringError("Corpus references must stay within their directory")
    root = Path(base_dir).resolve()
    target = (root / path).resolve()
    if not target.is_relative_to(root):
        raise ScoringError("Corpus references cannot escape through symlinks")
    try:
        with target.open("rb") as handle:
            raw = handle.read(64 * 1024 * 1024 + 1)
        if len(raw) > 64 * 1024 * 1024 or sha256(raw).hexdigest() != reference["sha256"]:
            raise ScoringError("Corpus content does not match its frozen hash")
        def unique(pairs):
            result = {}
            for name, value in pairs:
                if name in result:
                    raise ScoringError("Duplicate JSON property")
                result[name] = value
            return result
        value = json.loads(raw, object_pairs_hook=unique,
                           parse_constant=lambda _: (_ for _ in ()).throw(ScoringError("Nonfinite JSON")))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ScoringError("Could not read a frozen JSON corpus reference") from error
    if not isinstance(value, dict):
        raise ScoringError("Corpus JSON references must contain objects")
    canonical_hash(value)  # Also reject numeric overflow such as JSON 1e999.
    return value


def _parts(path):
    if not isinstance(path, str) or not path.startswith("/") or re.search(r"~(?![01])", path):
        raise ScoringError("Expected a valid non-root JSON pointer")
    return [part.replace("~1", "/").replace("~0", "~") for part in path[1:].split("/")]


def _get(value, path):
    for part in _parts(path):
        if isinstance(value, dict):
            value = value.get(part, MISSING)
        elif isinstance(value, list) and re.fullmatch(r"0|[1-9][0-9]*", part) and int(part) < len(value):
            value = value[int(part)]
        else:
            return MISSING
    return value


def _pointer(path, name):
    return path + "/" + str(name).replace("~", "~0").replace("/", "~1")


def _schema_node(schema, path):
    node = schema
    for part in _parts(path):
        node = node["items"] if node["type"] == "array" else node["properties"][part]
    return node


def _leaves(value, path=""):
    if isinstance(value, dict) and value:
        return {key: item for name, child in value.items() for key, item in _leaves(child, _pointer(path, name)).items()}
    if isinstance(value, list) and value:
        return {key: item for index, child in enumerate(value) for key, item in _leaves(child, _pointer(path, index)).items()}
    return {path: value}


def _equal(kind, expected, actual):
    if actual is MISSING:
        return False
    if expected is None:
        return actual is None
    if kind == "string":
        return isinstance(actual, str) and _text(expected) == _text(actual)
    if kind == "date":
        try:
            return isinstance(actual, str) and bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", actual)) and date.fromisoformat(actual) == date.fromisoformat(expected)
        except ValueError:
            return False
    if kind in {"decimal", "number"}:
        try:
            return type(actual) in {int, float, Decimal} and _number(actual) == _number(expected)
        except ScoringError:
            return False
    if kind == "decimal_string":
        return isinstance(actual, str) and bool(re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", actual)) and _number(actual) == _number(expected)
    if kind == "integer":
        return type(actual) is int and actual == expected
    if kind == "boolean":
        return type(actual) is bool and actual == expected
    raise ScoringError("Unsupported oracle value type")


def _pages(value, *, parsed=False):
    pages = value.get("pages") if isinstance(value, dict) else None
    if not isinstance(pages, list) or not pages:
        return None
    result = {}
    for page in pages:
        if (not isinstance(page, dict) or type(page.get("page_number")) is not int or page["page_number"] < 1
                or page["page_number"] in result or not isinstance(page.get("text"), str)):
            return None
        content = page["text"]
        if parsed:
            if set(page) != {"page_number", "text", "tables"}:
                return None
            tables = page.get("tables")
            if not isinstance(tables, list):
                return None
            for table in tables:
                if (not isinstance(table, dict) or set(table) != {"id", "headers", "rows", "caption"} or not isinstance(table.get("id"), str)
                        or not isinstance(table.get("headers"), list) or not table["headers"] or not all(isinstance(cell, str) for cell in table["headers"])
                        or not isinstance(table.get("rows"), list)
                        or any(not isinstance(row, list) or len(row) != len(table["headers"]) or not all(isinstance(cell, str) for cell in row) for row in table["rows"])
                        or table.get("caption") is not None and not isinstance(table.get("caption"), str)):
                    return None
                content += "\n" + "\n".join(" ".join(row) for row in [table["headers"], *table["rows"]])
                if table.get("caption"):
                    content += "\n" + table["caption"]
        result[page["page_number"]] = content
    return result


def _quote_in(quote, page_number, pages):
    return isinstance(quote, str) and bool(_text(quote)) and page_number in pages and _text(quote) in _text(pages[page_number])


def _anchors_valid(anchors, independent):
    return isinstance(anchors, list) and all(isinstance(anchor, dict) and type(anchor.get("page_number")) is int
        and _quote_in(anchor.get("quote"), anchor["page_number"], independent) for anchor in anchors)


def _support(references, anchors, independent, actual_input, *, optional=False):
    if not isinstance(references, list):
        return False
    if not references:
        return bool(optional and not anchors)
    if any(not isinstance(ref, dict) or type(ref.get("page_number")) is not int
           or not _quote_in(ref.get("quote"), ref["page_number"], independent)
           or not _quote_in(ref.get("quote"), ref["page_number"], actual_input) for ref in references):
        return False
    # Every independently chosen anchor must be covered by a relevant quote.
    # Merely appearing elsewhere on the same page cannot satisfy this test.
    return all(any(ref["page_number"] == anchor["page_number"] and _text(anchor["quote"]) in _text(ref["quote"])
                   for ref in references) for anchor in anchors)


def _schema_coverage(schema, oracle):
    try:
        schema = validate_schema(schema)
    except (ValueError, TypeError) as error:
        raise ScoringError("Invalid extraction schema") from error
    scalar, arrays = {}, {}
    def walk(node, path):
        if node["type"] == "object":
            for name, child in node["properties"].items(): walk(child, _pointer(path, name))
        elif node["type"] == "array":
            arrays[path] = node["items"]
        else:
            scalar[path] = "date" if node.get("format") == "date" else node["type"]
    walk(schema, "")
    fields = {field["path"]: field for field in oracle["fields"]}
    tables = {table["path"]: table for table in oracle["tables"]}
    if set(fields) != set(scalar) or set(tables) != set(arrays):
        raise ScoringError("The independent oracle must cover every extraction schema field and table")
    def same_type(expected, kind): return expected == kind or expected == "decimal" and kind in {"number", "string"}
    if any(not same_type(fields[path]["type"], kind) for path, kind in scalar.items()):
        raise ScoringError("Oracle and schema scalar types disagree")
    for path, node in arrays.items():
        table = tables[path]
        if set(table["columns"]) != set(node["properties"]) or any(not same_type(table["column_types"][name],
                "date" if child.get("format") == "date" else child["type"]) for name, child in node["properties"].items()):
            raise ScoringError("Oracle and schema table columns disagree")


def _valid_expected(kind, value):
    if value is None:
        return True
    if kind == "decimal":
        try:
            _number(value)
            return not isinstance(value, str) or bool(re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", value))
        except ScoringError:
            return False
    return _equal(kind, value, value)


def _validate_oracle(case, oracle, independent, schema):
    if (oracle.get("schema_version") != "taffybop-comparison-oracle/1" or oracle.get("case_id") != case["id"]
            or oracle.get("complete_schema") is not True or oracle.get("coverage") != "selected_claims"):
        raise ScoringError("An exact case oracle with explicit complete extraction-schema coverage is required")
    targets = set()
    for field in oracle.get("fields", []):
        path = field.get("path"); _parts(path)
        if (path in targets or field.get("type") not in TYPES or field.get("status") not in {"found", "missing", "ambiguous"}
                or type(field.get("critical")) is not bool or "value" not in field
                or not _valid_expected(field["type"], field["value"])
                or (field["status"] == "found") != (field["value"] is not None)
                or not _anchors_valid(field.get("anchors"), independent)
                or field["status"] != "missing" and not field["anchors"]):
            raise ScoringError("Invalid or unsupported independent field oracle")
        targets.add(path)
    for table in oracle.get("tables", []):
        path = table.get("path"); _parts(path)
        columns = table.get("columns")
        if (path in targets or not isinstance(columns, list) or not columns or len(set(columns)) != len(columns)
                or set(table.get("column_types", {})) != set(columns) or any(kind not in TYPES for kind in table["column_types"].values())
                or not set(table.get("critical_columns", [])).issubset(columns) or not isinstance(table.get("rows"), list)):
            raise ScoringError("Invalid independent table oracle")
        targets.add(path)
        for row in table["rows"]:
            if set(row.get("values", {})) != set(columns) or set(row.get("anchors", {})) != set(columns):
                raise ScoringError("Every row column needs a value and independent support anchors")
            if any(not _valid_expected(table["column_types"][column], row["values"][column])
                   or row["values"][column] is not None and not row["anchors"][column]
                   or not _anchors_valid(row["anchors"][column], independent) for column in columns):
                raise ScoringError("Table support anchors must occur in the independent transcript")
    if not targets:
        raise ScoringError("No extraction targets were registered")
    ids = set()
    for anchor in oracle.get("parse_anchors", []):
        if (anchor.get("id") in ids or not isinstance(anchor.get("id"), str) or type(anchor.get("critical")) is not bool
                or not _quote_in(anchor.get("text"), anchor.get("page_number"), independent)):
            raise ScoringError("Parse anchors must identify independent source text")
        ids.add(anchor["id"])
    positions = defaultdict(int)
    for table in oracle.get("parse_tables", []):
        page = table.get("page_number")
        index = table.get("table_index", positions[page]); positions[page] += 1
        rows = table.get("rows")
        if (page not in independent or type(index) is not int or index < 0 or not isinstance(rows, list)
                or not isinstance(table.get("headers"), list) or not table["headers"]
                or any(not isinstance(row, list) or len(row) != len(table["headers"]) for row in rows)
                or not all(isinstance(cell, str) for row in [table["headers"], *rows] for cell in row)
                or type(table.get("complete", True)) is not bool):
            raise ScoringError("Invalid independent parse table")
        indices = table.get("row_indices", list(range(len(rows))))
        if (not table.get("complete", True) and "row_indices" not in table or len(indices) != len(rows)
                or any(type(value) is not int or value < 0 for value in indices)
                or indices != sorted(set(indices)) or table.get("complete", True) and indices != list(range(len(rows)))):
            raise ScoringError("Selected parse rows require explicit ordered printed row positions")
    _schema_coverage(schema, oracle)


def _extract_score(oracle, schema, independent, actual_input, attempt):
    output = attempt.get("output") if attempt and attempt["status"] == "completed" else None
    shape = isinstance(output, dict) and set(output) == {"values", "evidence", "ambiguous"} and isinstance(output.get("values"), dict)
    values = output["values"] if shape else {}
    evidence = output.get("evidence") if shape else {}
    ambiguous = output.get("ambiguous") if shape else []
    shape = bool(shape and isinstance(evidence, dict) and isinstance(ambiguous, list)
                 and all(isinstance(path, str) for path in ambiguous) and len(set(ambiguous)) == len(ambiguous))
    runtime_fields, issues = {}, ("invalid_output",)
    if shape:
        try:
            # Benchmark oracles explicitly permit date/decimal normalization.
            # Product literal-value-in-quote checks would reject an ISO date
            # quoted as "30 September 2024" or "27504" quoted as "27,504".
            # Keep schema/type checks, then verify independent anchors below.
            _, checked, issues = validate_values(schema, values, evidence=evidence, ambiguous=ambiguous)
            runtime_fields = {field.path: field for field in checked}
        except (InvalidExtraction, ValueError, TypeError, RecursionError):
            shape = False
    fields, rows, expected_paths = [], [], set()
    bad_source_evidence = False
    for path in runtime_fields:
        value = _get(values, path)
        refs = evidence.get(path, [])
        if (not isinstance(refs, list) or value is not None and value is not MISSING and not refs
                or isinstance(refs, list) and any(not isinstance(ref, dict) or type(ref.get("page_number")) is not int
                    or not _quote_in(ref.get("quote"), ref["page_number"], actual_input) for ref in refs)):
            bad_source_evidence = True

    def field_score(path, kind, expected, status, critical, anchors):
        expected_paths.add(path)
        actual = _get(values, path)
        metadata = runtime_fields.get(path)
        actual_status = metadata.status if metadata else None
        comparison_kind = "decimal_string" if kind == "decimal" and _schema_node(schema, path)["type"] == "string" else kind
        matched = _equal(comparison_kind, expected, actual)
        support = _support(evidence.get(path, []) if isinstance(evidence, dict) else None, anchors, independent, actual_input,
                           optional=status == "missing" and actual is None)
        status_match = actual_status == status
        # Required nulls remain marked missing; missing is a valid oracle outcome.
        strict = bool(shape and actual is not MISSING and matched and status_match and support)
        wrong = bool(actual is not MISSING and actual is not None and not matched)
        return {"path": path, "expected_status": status, "actual_status": actual_status,
                "critical": critical, "value_match": matched, "status_match": status_match, "evidence_match": support,
                "strict_match": strict, "present": status == "found", "abstained": bool(shape and actual is None),
                "covered": bool(shape and actual is not MISSING and actual is not None), "not_emitted": actual is MISSING,
                "false_present": bool(status in {"missing", "ambiguous"} and actual is not MISSING and actual is not None),
                "unsupported_nonnull": bool(actual is not MISSING and actual is not None and not support),
                "critical_error": bool(critical and shape and not (matched and status_match)),
                "critical_wrong_value": bool(critical and wrong),
                "critical_wrong_unflagged": bool(critical and wrong and actual_status == "found")}

    for field in oracle["fields"]:
        fields.append(field_score(field["path"], field["type"], field["value"], field["status"], field["critical"], field["anchors"]))
    for table in oracle["tables"]:
        actual = _get(values, table["path"])
        actual_rows = actual if isinstance(actual, list) else []
        if not table["rows"]:
            expected_paths.add(table["path"])
        positions = []
        for index, row in enumerate(table["rows"]):
            columns = [field_score(_pointer(_pointer(table["path"], index), column), table["column_types"][column],
                                  row["values"][column], "found" if row["values"][column] is not None else "missing",
                                  column in table["critical_columns"], row["anchors"][column]) for column in table["columns"]]
            exact = index < len(actual_rows) and isinstance(actual_rows[index], dict) and set(actual_rows[index]) == set(table["columns"])
            positions.append({"index": index, "exact_match": bool(exact and all(field["strict_match"] for field in columns)), "columns": columns})
        rows.append({"path": table["path"], "expected_count": len(table["rows"]), "actual_count": len(actual_rows),
                     "missing": max(0, len(table["rows"]) - len(actual_rows)), "extra": max(0, len(actual_rows) - len(table["rows"])),
                     "positions": positions, "complete": bool(shape and isinstance(actual, list) and len(actual_rows) == len(table["rows"]) and all(row["exact_match"] for row in positions))})
    extra = sorted(set(_leaves(values)) - expected_paths - ({""} if not values else set()))
    unknown_evidence = sorted((set(evidence) | set(ambiguous)) - expected_paths) if shape else []
    extra_critical, extra_critical_unflagged = 0, 0
    for table in oracle["tables"]:
        actual_rows = _get(values, table["path"])
        if isinstance(actual_rows, list):
            for index in range(len(table["rows"]), len(actual_rows)):
                for column in table["critical_columns"]:
                    path = _pointer(_pointer(table["path"], index), column)
                    actual = _get(values, path)
                    if actual is not MISSING and actual is not None:
                        extra_critical += 1
                        extra_critical_unflagged += bool(runtime_fields.get(path) and runtime_fields[path].status == "found")
    all_fields = fields + [column for table in rows for row in table["positions"] for column in row["columns"]]
    return {"format_valid": shape, "fields": fields, "tables": rows, "extra_paths": extra,
            "unknown_evidence_paths": unknown_evidence,
            "extra_critical_values": extra_critical, "extra_critical_unflagged": extra_critical_unflagged,
            "review_required": bool(output is not None and (issues or ambiguous or bad_source_evidence)),
            "accepted": bool(shape and not extra and not unknown_evidence and all(field["strict_match"] for field in all_fields) and all(table["complete"] for table in rows)),
            "straight_through_accepted": bool(shape and not issues and not ambiguous and not bad_source_evidence and not extra and not unknown_evidence
                                              and all(field["strict_match"] for field in all_fields) and all(table["complete"] for table in rows))}


def _parse_score(oracle, independent, attempt):
    output = attempt.get("output") if attempt and attempt["status"] == "completed" else None
    pages = _pages(output, parsed=True)
    ordered = [page["page_number"] for page in output["pages"]] if pages else []
    valid = bool(pages is not None and ordered == list(independent) and set(output) == {"pages"})
    pages = pages or {}
    anchors = [{"id": anchor["id"], "critical": anchor["critical"], "matched": bool(valid and _quote_in(anchor["text"], anchor["page_number"], pages))} for anchor in oracle["parse_anchors"]]
    positions = defaultdict(int)
    tables = []
    output_pages = {page["page_number"]: page for page in output["pages"]} if valid else {}
    for expected in oracle["parse_tables"]:
        page = expected["page_number"]
        index = expected.get("table_index", positions[page]); positions[page] += 1
        actual_tables = output_pages.get(page, {}).get("tables", [])
        actual = actual_tables[index] if index < len(actual_tables) else None
        headers = bool(actual and len(actual["headers"]) == len(expected["headers"]) and all(_text(a) == _text(b) for a, b in zip(actual["headers"], expected["headers"])))
        indices = expected.get("row_indices", list(range(len(expected["rows"]))))
        actual_rows = actual["rows"] if actual else []
        matched = [bool(actual and row_index < len(actual_rows) and len(actual_rows[row_index]) == len(row)
                        and all(_text(a) == _text(b) for a, b in zip(actual_rows[row_index], row))) for row_index, row in zip(indices, expected["rows"])]
        complete = expected.get("complete", True)
        tables.append({"id": expected["id"], "page_number": page, "table_index": index,
                       "coverage": "complete_table" if complete else "selected_rows", "headers_match": headers,
                       "row_positions": [{"index": position, "exact_match": match} for position, match in zip(indices, matched)],
                       "missing_rows": max(0, len(expected["rows"]) - len(actual_rows)) if complete else sum(position >= len(actual_rows) for position in indices),
                       "extra_rows": max(0, len(actual_rows) - len(expected["rows"])) if complete else None,
                       "accepted": bool(valid and headers and all(matched) and (not complete or len(actual_rows) == len(expected["rows"])))})
    return {"format_valid": valid, "anchors": anchors, "tables": tables,
            "accepted": bool(valid and (anchors or tables) and all(anchor["matched"] for anchor in anchors) and all(table["accepted"] for table in tables)),
            "whole_document_fidelity_established": False,
            "coverage": "selected_claims_only"}


def _metrics(slots):
    extracts = [slot for slot in slots if slot["stage"] != "vision_parse"]
    completed_extracts = [slot for slot in extracts if slot["status"] == "completed"]
    parses = [slot for slot in slots if slot["stage"] == "vision_parse"]
    scalar = [field for slot in extracts for field in slot["score"]["fields"]]
    table_rows = [row for slot in extracts for table in slot["score"]["tables"] for row in table["positions"]]
    fields = scalar + [field for row in table_rows for field in row["columns"]]
    present = [field for field in fields if field["present"]]
    parse_anchors = [anchor for slot in parses for anchor in slot["score"]["anchors"]]
    parse_rows = [row for slot in parses for table in slot["score"]["tables"] for row in table["row_positions"]]
    return {"planned_slots": len(slots), "observed_slots": sum(slot["status"] != "unobserved" for slot in slots),
            "status_counts": dict(Counter(slot["status"] for slot in slots)),
            "accepted": _ratio(sum(slot["score"]["accepted"] for slot in slots), len(slots)),
            "strict_scalar": _ratio(sum(field["strict_match"] for field in scalar), len(scalar)),
            "strict_row_positions": _ratio(sum(row["exact_match"] for row in table_rows), len(table_rows)),
            "present_coverage": _ratio(sum(field["covered"] for field in present), len(present)),
            "incorrect_abstentions": sum(field["abstained"] for field in present),
            "missing_output_targets": sum(field["not_emitted"] for field in fields),
            "evidence_support": _ratio(sum(field["evidence_match"] for field in fields), len(fields)),
            "false_present": sum(field["false_present"] for field in fields),
            "unsupported_nonnull": sum(field["unsupported_nonnull"] for field in fields),
            "critical_errors": sum(field["critical_error"] for field in fields) + sum(slot["score"]["extra_critical_values"] for slot in extracts),
            "critical_wrong_values": sum(field["critical_wrong_value"] for field in fields) + sum(slot["score"]["extra_critical_values"] for slot in extracts),
            "critical_wrong_unflagged": sum(field["critical_wrong_unflagged"] for field in fields) + sum(slot["score"]["extra_critical_unflagged"] for slot in extracts),
            "unexpected_output_paths": sum(len(slot["score"]["extra_paths"]) for slot in extracts),
            "missing_rows": sum(table["missing"] for slot in extracts for table in slot["score"]["tables"]),
            "extra_rows": sum(table["extra"] for slot in extracts for table in slot["score"]["tables"]),
            "complete_extraction_tables": _ratio(sum(table["complete"] for slot in extracts for table in slot["score"]["tables"]), sum(len(slot["score"]["tables"]) for slot in extracts)),
            "review_required": _ratio(sum(slot["score"]["review_required"] for slot in completed_extracts), len(completed_extracts)),
            "straight_through_accepted": _ratio(sum(slot["score"]["straight_through_accepted"] for slot in extracts), len(extracts)),
            "parse_anchors": _ratio(sum(anchor["matched"] for anchor in parse_anchors), len(parse_anchors)),
            "critical_parse_anchor_misses": sum(anchor["critical"] and not anchor["matched"] for anchor in parse_anchors),
            "parse_row_positions": _ratio(sum(row["exact_match"] for row in parse_rows), len(parse_rows))}


def _costs(slots):
    # A blocked slot has no dispatch, input, or provider cost. Missing records do
    # not prove no dispatch, and remain unknown rather than an invented zero.
    dispatched = [slot for slot in slots if slot["status"] != "blocked"]
    observed = [_measurement(slot.get("observed_usd")) for slot in dispatched]
    estimated = [_measurement(slot.get("estimated_usd")) for slot in dispatched]
    stages = {slot["stage"] for slot in slots}
    acceptance_stage = "parsed_extract" if "parsed_extract" in stages else next(iter(stages)) if len(stages) == 1 else None
    acceptance_slots = [slot for slot in slots if slot["stage"] == acceptance_stage]
    parent_groups = defaultdict(list)
    for slot in acceptance_slots:
        parent_groups[(slot["parent_id"], slot["model_id"])].append(slot)
    accepted_parents = sum(len(members) == 3 and all(slot["score"]["accepted"] for slot in members) for members in parent_groups.values())
    summary = {"observed": _distribution(observed), "estimated": _distribution(estimated),
               "blocked_without_dispatch": len(slots) - len(dispatched),
               "acceptance_stage": acceptance_stage,
               "accepted_document_runs": sum(slot["score"]["accepted"] for slot in acceptance_slots),
               "accepted_parent_model_pairs_all_repeats": accepted_parents}
    for kind in ("observed", "estimated"):
        measurement = summary[kind]
        total = Decimal(measurement["known_sum"] or "0") if measurement["unknown"] == 0 else None
        measurement["total"] = str(total) if total is not None else None
        measurement["cost_per_accepted_document_run"] = str(total / summary["accepted_document_runs"]) if total is not None and summary["accepted_document_runs"] else None
        measurement["cost_per_accepted_parent_model_pair"] = str(total / accepted_parents) if total is not None and accepted_parents else None
    return summary


def _workflows(slots):
    result = {}
    for model in sorted({slot["model_id"] for slot in slots}):
        cohorts = {"overall": [slot for slot in slots if slot["model_id"] == model]}
        for category, split in sorted({(slot["category"], slot["split"]) for slot in slots if slot["model_id"] == model}):
            cohorts[f"{category}/{split}"] = [slot for slot in slots if (slot["model_id"], slot["category"], slot["split"]) == (model, category, split)]
        for name, cohort in cohorts.items():
            for workflow, stages in (("control_extract", {"control_extract"}), ("end_to_end", {"vision_parse", "parsed_extract"})):
                members = [slot for slot in cohort if slot["stage"] in stages]
                terminal_stage = "parsed_extract" if workflow == "end_to_end" else "control_extract"
                document_runs = defaultdict(list)
                for slot in members: document_runs[(slot["case_id"], slot["repeat_index"])].append(slot)
                latencies = []
                for run in document_runs.values():
                    parts = [Decimal(0) if slot["status"] == "blocked" else _measurement(slot["latency_ms"]) for slot in run]
                    latencies.append(str(sum(parts)) if len(run) == len(stages) and all(part is not None for part in parts) else None)
                result[f"{model}/{name}/{workflow}"] = {
                    "included_stages": sorted(stages), "metrics": _metrics([slot for slot in members if slot["stage"] == terminal_stage]),
                    "cost_usd": _costs(members), "provider_latency_sum_ms": _distribution(latencies),
                    "latency_scope": "sum_of_measured_provider_calls_excludes_orchestration_and_queue_time",
                }
    return result


def score_campaign(manifest, observations, *, base_dir: Path):
    """Score frozen benchmark dictionaries without networking or product writes.

    Campaign provisioning validates the full operational manifest separately.
    This boundary independently checks scoring custody, identities and budgets.
    """
    if not isinstance(manifest, dict) or manifest.get("schema_version") != "taffybop-comparison/1":
        raise ScoringError("Unsupported campaign manifest")
    if not isinstance(observations, dict) or observations.get("schema_version") != "taffybop-comparison-observations/1" or observations.get("campaign_sha256") != canonical_hash(manifest):
        raise ScoringError("Observations do not bind the exact frozen campaign")
    models = [model["id"] for model in manifest["models"]]
    if len(models) != 2 or len(set(models)) != 2 or manifest.get("repetitions") != 3 or {stage["id"] for stage in manifest["stages"]} != set(STAGES) or len(manifest["stages"]) != 3:
        raise ScoringError("The paired campaign requires two models, three stages and three repeats")
    cases = manifest["cases"]
    if not cases or len({case["id"] for case in cases}) != len(cases) or len({case["parent_id"] for case in cases}) != len(cases):
        raise ScoringError("Cases must have distinct independent parent identities")
    if manifest.get("max_attempts") != len(cases) * len(models) * len(STAGES) * 3:
        raise ScoringError("Campaign attempt ceiling must equal its complete planned slots")
    loaded = {}
    for case in cases:
        if case.get("category") not in CATEGORIES or case.get("split") not in {"development", "holdout"} or case.get("gold_review_status") not in {"pending", "agent_reviewed", "human_reviewed"}:
            raise ScoringError("Every independent case needs category, split and review status")
        if case.get("historical_exposure") is True and case["split"] == "holdout":
            raise ScoringError("Previously exposed source material cannot be a fresh holdout")
        transcript = _read_ref(base_dir, case["text"])
        independent = _pages(transcript)
        if independent is None:
            raise ScoringError("The independent transcript needs unique numbered text pages")
        oracle = _read_ref(base_dir, case["oracle"])
        schema = _read_ref(base_dir, case["extraction_schema"])
        _validate_oracle(case, oracle, independent, schema)
        loaded[case["id"]] = (case, transcript, independent, oracle, schema)
    attempts = observations.get("attempts")
    if not isinstance(attempts, list):
        raise ScoringError("Campaign observations require an attempt ledger")
    indexed, ids = {}, {}
    for attempt in attempts:
        if not isinstance(attempt, dict):
            raise ScoringError("Invalid attempt")
        key = (attempt.get("case_id"), attempt.get("model_id"), attempt.get("stage"), attempt.get("repeat_index"))
        if (key[0] not in loaded or key[1] not in models or key[2] not in STAGES or type(key[3]) is not int or not 0 <= key[3] < 3
                or key in indexed or not isinstance(attempt.get("attempt_id"), str) or not attempt["attempt_id"] or attempt["attempt_id"] in ids):
            raise ScoringError("Duplicate, retried or out-of-scope campaign slot")
        if attempt.get("status") not in {"completed", "failed", "unknown", "blocked"} or attempt.get("evidence_kind") not in {"live", "simulation"}:
            raise ScoringError("Attempt status and execution provenance must be explicit")
        if attempt["status"] == "blocked":
            if attempt.get("error_code") not in BLOCKED_CODES or any(attempt.get(name) is not None for name in ("input_sha256", "request_sha256", "output", "raw_sha256", "input_tokens", "output_tokens", "estimated_usd", "observed_usd")):
                raise ScoringError("A blocked stage cannot invent a dispatch, output or usage")
        elif any(not HASH.fullmatch(str(attempt.get(name, ""))) for name in ("request_sha256", "input_sha256")):
            raise ScoringError("Dispatched attempts require exact request and input hashes")
        if attempt["status"] != "completed" and attempt.get("output") is not None:
            raise ScoringError("Failed or uncertain attempts cannot supply accepted output")
        if attempt["status"] == "completed":
            if not isinstance(attempt.get("output"), dict):
                raise ScoringError("Completed attempts require an original JSON object response")
            canonical_hash(attempt["output"])
        for name in ("latency_ms", "estimated_usd", "observed_usd"):
            _measurement(attempt.get(name))
        for name in ("input_tokens", "output_tokens"):
            if attempt.get(name) is not None and (type(attempt[name]) is not int or attempt[name] < 0):
                raise ScoringError("Token usage must be observed nonnegative integers")
        if attempt.get("observed_usd") is not None and (not isinstance(attempt.get("cost_evidence_ref"), str) or not attempt["cost_evidence_ref"].strip()):
            raise ScoringError("Observed cost requires a receipt or ledger evidence reference")
        indexed[key] = attempt; ids[attempt["attempt_id"]] = attempt
    for key, attempt in indexed.items():
        if key[2] == "control_extract" and attempt["status"] != "blocked" and attempt["input_sha256"] != canonical_hash(loaded[key[0]][1]):
            raise ScoringError("Control extraction must bind the shared independent transcript")
        if key[2] == "vision_parse" and attempt["status"] != "blocked":
            image_identity = {"page_images": [{name: image[name] for name in ("page_number", "original_page_number", "sha256", "width", "height", "media_type")}
                                               for image in loaded[key[0]][0]["page_images"]]}
            if attempt["input_sha256"] != canonical_hash(image_identity):
                raise ScoringError("Vision parsing must bind the exact ordered source image identities")
        if key[2] != "parsed_extract":
            continue
        parent = indexed.get((key[0], key[1], "vision_parse", key[3]))
        expected_parent = parent["attempt_id"] if parent else canonical_hash({"campaign_sha256": canonical_hash(manifest),
            "case_id": key[0], "model_id": key[1], "stage": "vision_parse", "repeat_index": key[3]})
        if attempt.get("parent_attempt_id") != expected_parent or parent and parent["evidence_kind"] != attempt["evidence_kind"]:
            raise ScoringError("Parsed extraction must reference its exact model/case/repeat parent")
        usable = bool(parent and parent["status"] == "completed" and _pages(parent.get("output"), parsed=True) is not None)
        if attempt["status"] == "blocked":
            if usable and attempt["error_code"] == "parent_parse_unavailable":
                raise ScoringError("A usable parent cannot be labeled unavailable")
        elif not usable or attempt["input_sha256"] != canonical_hash(parent["output"]):
            raise ScoringError("Parsed extraction input must bind the entire actual parent output")
    slots = []
    for case, transcript, independent, oracle, schema in loaded.values():
        for model in models:
            for repeat in range(3):
                for stage in STAGES:
                    attempt = indexed.get((case["id"], model, stage, repeat))
                    actual_input = independent
                    if stage == "parsed_extract":
                        parent = indexed.get((case["id"], model, "vision_parse", repeat))
                        actual_input = _pages(parent.get("output"), parsed=True) or {} if parent else {}
                    score = _parse_score(oracle, independent, attempt) if stage == "vision_parse" else _extract_score(oracle, schema, independent, actual_input, attempt)
                    slots.append({"case_id": case["id"], "parent_id": case["parent_id"], "category": case["category"], "split": case["split"],
                                  "model_id": model, "stage": stage, "repeat_index": repeat,
                                  "attempt_id": attempt["attempt_id"] if attempt else None, "status": attempt["status"] if attempt else "unobserved",
                                  "evidence_kind": attempt["evidence_kind"] if attempt else None,
                                  "latency_ms": attempt.get("latency_ms") if attempt else None,
                                  "estimated_usd": attempt.get("estimated_usd") if attempt else None,
                                  "observed_usd": attempt.get("observed_usd") if attempt else None,
                                  "input_tokens": attempt.get("input_tokens") if attempt else None,
                                  "output_tokens": attempt.get("output_tokens") if attempt else None,
                                  "score": score})
    groups = {key: {} for key in ("model", "category", "model_stage", "model_category_stage", "model_category_split_stage", "split")}
    selectors = {"model": lambda slot: slot["model_id"], "category": lambda slot: slot["category"], "split": lambda slot: slot["split"],
                 "model_stage": lambda slot: f'{slot["model_id"]}/{slot["stage"]}',
                 "model_category_stage": lambda slot: f'{slot["model_id"]}/{slot["category"]}/{slot["stage"]}',
                 "model_category_split_stage": lambda slot: f'{slot["model_id"]}/{slot["category"]}/{slot["split"]}/{slot["stage"]}'}
    for key, selector in selectors.items():
        for name in sorted({selector(slot) for slot in slots}):
            members = [slot for slot in slots if selector(slot) == name]
            groups[key][name] = {"metrics": _metrics(members), "cost_usd": _costs(members),
                                 "latency_ms": _distribution([slot["latency_ms"] for slot in members if slot["status"] != "blocked"]),
                                 "usage_tokens": {kind: _distribution([slot[kind] for slot in members if slot["status"] != "blocked"]) for kind in ("input_tokens", "output_tokens")}}
    pair_index = {(slot["case_id"], slot["model_id"], slot["stage"], slot["repeat_index"]): slot for slot in slots}
    paired, stability, parser_contribution = [], [], []
    for case in cases:
        for stage in STAGES:
            wins = Counter()
            for repeat in range(3):
                left, right = [pair_index[(case["id"], model, stage, repeat)] for model in models]
                if any(slot["status"] in {"unobserved", "unknown"} for slot in (left, right)):
                    wins["unmatched"] += 1
                elif left["score"]["accepted"] == right["score"]["accepted"]:
                    wins["both_accepted" if left["score"]["accepted"] else "neither_accepted"] += 1
                else:
                    wins[models[0] if left["score"]["accepted"] else models[1]] += 1
            paired.append({"case_id": case["id"], "category": case["category"], "split": case["split"], "stage": stage,
                           "wins": {model: wins[model] for model in models}, "both_accepted": wins["both_accepted"],
                           "neither_accepted": wins["neither_accepted"], "unmatched": wins["unmatched"]})
            for model in models:
                repetitions = [indexed.get((case["id"], model, stage, repeat)) for repeat in range(3)]
                completed = [attempt for attempt in repetitions if attempt and attempt["status"] == "completed"]
                hashes = [canonical_hash(attempt["output"]) for attempt in completed]
                value_hashes = [canonical_hash(attempt["output"].get("values")) for attempt in completed] if stage != "vision_parse" else hashes
                evidence_hashes = [canonical_hash({"evidence": attempt["output"].get("evidence"), "ambiguous": attempt["output"].get("ambiguous")}) for attempt in completed] if stage != "vision_parse" else []
                all_accepted = all(pair_index[(case["id"], model, stage, repeat)]["score"]["accepted"] for repeat in range(3))
                stability.append({"case_id": case["id"], "model_id": model, "stage": stage, "completed_repeats": len(completed),
                                  "distinct_exact_outputs": len(set(hashes)), "all_three_identical": len(completed) == 3 and len(set(hashes)) == 1,
                                  "distinct_value_outputs": len(set(value_hashes)),
                                  "distinct_evidence_and_ambiguity_outputs": len(set(evidence_hashes)) if stage != "vision_parse" else None,
                                  "all_three_accepted": all_accepted,
                                  "stable_but_not_all_accepted": len(completed) == 3 and len(set(hashes)) == 1 and not all_accepted})
        for model in models:
            counts = Counter()
            for repeat in range(3):
                control = pair_index[(case["id"], model, "control_extract", repeat)]
                parsed = pair_index[(case["id"], model, "parsed_extract", repeat)]
                if any(slot["status"] in {"unknown", "unobserved"} for slot in (control, parsed)):
                    counts["unmatched"] += 1
                else:
                    counts[("control_accepted" if control["score"]["accepted"] else "control_failed") + ("_parsed_accepted" if parsed["score"]["accepted"] else "_parsed_failed")] += 1
            parser_contribution.append({"case_id": case["id"], "model_id": model, "outcomes": dict(counts),
                                        "interpretation": "paired_stage_association_not_causal_proof"})
    decisions = {}
    for category in sorted({case["category"] for case in cases}):
        members = [slot for slot in slots if slot["category"] == category and slot["split"] == "holdout"]
        blockers = []
        if not any(slot["attempt_id"] for slot in members): blockers.append("no_observations")
        if not members: blockers.append("no_independent_holdout_cases")
        if any(slot["status"] in {"unknown", "unobserved"} for slot in members): blockers.append("planned_slots_incomplete_or_uncertain")
        if any(slot["evidence_kind"] == "simulation" for slot in members): blockers.append("simulation_is_not_model_quality")
        if any(case["gold_review_status"] == "pending" for case in cases if case["category"] == category and case["split"] == "holdout"): blockers.append("ground_truth_review_pending")
        metrics = [_metrics([slot for slot in members if slot["model_id"] == model and slot["stage"] == "parsed_extract"]) for model in models]
        winner = None
        if not blockers:
            for index, model in enumerate(models):
                own, other = metrics[index], metrics[1 - index]
                if (own["accepted"]["passed"] > other["accepted"]["passed"] and own["critical_wrong_unflagged"] <= other["critical_wrong_unflagged"]
                        and own["critical_wrong_values"] <= other["critical_wrong_values"]
                        and own["false_present"] <= other["false_present"] and own["unsupported_nonnull"] <= other["unsupported_nonnull"]):
                    winner = model
        decisions[category] = {"status": "unmeasured" if "no_observations" in blockers else "incomplete" if blockers else "provisional",
                               "winner": winner, "blockers": blockers,
                               "holdout_independent_parents": len({slot["parent_id"] for slot in members}),
                               "ground_truth_review_counts": dict(Counter(case["gold_review_status"] for case in cases if case["category"] == category and case["split"] == "holdout")),
                               "split": "holdout", "criterion": "more_accepted_holdout_end_to_end_slots_without_more_critical_wrong_false_present_or_unsupported_outputs",
                               "limitations": ["Selected claims on a small fixed corpus, not a general quality qualification.", "Agent review is not independent human ground-truth review."]}
    paired_summary = {}
    for category, split, stage in sorted({(pair["category"], pair["split"], pair["stage"]) for pair in paired}):
        selected = [pair for pair in paired if (pair["category"], pair["split"], pair["stage"]) == (category, split, stage)]
        paired_summary[f"{category}/{split}/{stage}"] = {"wins": {model: sum(pair["wins"][model] for pair in selected) for model in models},
            **{name: sum(pair[name] for pair in selected) for name in ("both_accepted", "neither_accepted", "unmatched")}}
    return {"schema_version": "taffybop-comparison-report/1", "campaign_sha256": canonical_hash(manifest),
            "campaign_id": manifest["campaign_id"], "independent_parents": len(cases), "planned_slots": len(slots),
            "observed_attempts": len(attempts), "summary": _metrics(slots), "groups": groups,
            "cost_usd": _costs(slots), "workflows": _workflows(slots), "paired": paired, "paired_summary": paired_summary, "repeat_stability": stability,
            "parser_contribution": parser_contribution, "category_decisions": decisions, "slots": slots,
            "live_qualification_eligible": False,
            "limitations": ["Outputs and receipt references are supplied snapshots; the scorer does not authenticate provider execution or billing.",
                            "Observed cost is separate from rate-based estimates; missing cost never becomes zero.",
                            "Parse scores cover independently registered anchors and table rows, not complete page fidelity.",
                            "Repeated outputs do not increase the number of independent documents.",
                            "No model calls, product records, or approval evidence are created by scoring."]}
