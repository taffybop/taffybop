"""Typed schema and exact source-evidence checks, independent of JSON mode.

Textual support is necessary, not a claim of semantic extraction accuracy.
Ambiguous or unsupported values require review; raw model bytes are retained.
"""

from datetime import date
from decimal import Decimal, InvalidOperation
import json
import math
import re
from typing import Any

from app.product.contracts import ParseResult
from app.product.extraction_models import Evidence, ExtractedField
from app.product.templates import validate_schema


class InvalidExtraction(ValueError):
    pass


def source_pages(parsed: ParseResult) -> list[dict]:
    section = parsed.text if parsed.text.state == "available" else parsed.markdown
    return [{"page_number": page.page_number, "occurrence": index + 1, "content": page.content}
            for index, page in enumerate(section.pages)]


def _text(value):
    return " ".join(value.split()).casefold()


def _quote_in_source(quote, content):
    # A quoted fragment cannot turn "Malice" into the value "Alice" or
    # truncate a larger identifier into a different supported identifier.
    prefix = r"(?<!\w)" if quote[0].isalnum() or quote[0] == "_" else ""
    suffix = r"(?!\w)" if quote[-1].isalnum() or quote[-1] == "_" else ""
    return re.search(prefix + re.escape(quote) + suffix, content) is not None


def _supports(value, quote):
    if isinstance(value, bool):
        tokens = set(re.findall(r"[a-z]+", quote.casefold()))
        return bool(tokens & ({"true", "yes"} if value else {"false", "no"}))
    if isinstance(value, (int, float)):
        wanted = Decimal(str(value))
        for match in re.findall(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?(?![\w.])", quote):
            try:
                if Decimal(match.replace(",", "")) == wanted:
                    return True
            except InvalidOperation:
                pass
        return False
    wanted = _text(str(value))
    return bool(wanted) and re.search(r"(?<!\w)" + re.escape(wanted) + r"(?!\w)", _text(quote)) is not None


def validate_values(schema: dict, values: dict, *, pages: list[dict] | None = None,
                    evidence: dict | None = None, ambiguous: list | None = None):
    schema = validate_schema(schema)
    if not isinstance(values, dict):
        raise InvalidExtraction("The extraction must return an object of values.")
    try:
        if len(json.dumps(values, allow_nan=False).encode()) > 1024 * 1024:
            raise InvalidExtraction("The extracted values exceed the supported size.")
    except (TypeError, ValueError, RecursionError, UnicodeError):
        raise InvalidExtraction("The extraction contains unsupported values.") from None
    checking_evidence = pages is not None
    evidence = {} if evidence is None else evidence
    ambiguous = [] if ambiguous is None else ambiguous
    if (not isinstance(evidence, dict) or len(evidence) > 10000
            or not isinstance(ambiguous, list) or len(ambiguous) > 10000
            or any(not isinstance(path, str) for path in ambiguous)):
        raise InvalidExtraction("The extraction evidence is invalid.")
    fields, global_issues = [], []
    visited = set()

    def field(node, value, path, required):
        visited.add(path)
        issues, refs = [], []
        kind = node["type"]
        if value is None:
            if required:
                issues.append("required_value_missing")
            if checking_evidence and path in evidence:
                supplied = evidence[path]
                if not isinstance(supplied, list) or len(supplied) > 3:
                    issues.append("evidence_invalid")
                else:
                    for item in supplied:
                        try:
                            reference = Evidence.model_validate(item)
                        except ValueError:
                            issues.append("evidence_invalid")
                            continue
                        if any(page["page_number"] == reference.page_number and _quote_in_source(reference.quote, page["content"])
                               for page in pages):
                            refs.append(reference)
                        else:
                            issues.append("evidence_not_in_source")
            status = "missing"
            if path in ambiguous:
                status = "ambiguous"
                issues.append("ambiguous_value")
            fields.append(ExtractedField(path=path, value=None, status=status, evidence=tuple(refs), issues=tuple(dict.fromkeys(issues))))
            return None
        valid = ((kind == "string" and isinstance(value, str) and len(value) <= node.get("maxLength", 10000))
                 or (kind == "integer" and type(value) is int)
                 or (kind == "number" and (type(value) is int or type(value) is float and math.isfinite(value)))
                 or (kind == "boolean" and type(value) is bool))
        if valid and kind in {"integer", "number"} and (type(value) is int or value.is_integer()) and abs(value) > 9007199254740991:
            valid = False
            issues.append("number_exceeds_safe_integer_range")
        if valid and node.get("format") == "date":
            try:
                valid = bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)) and date.fromisoformat(value) is not None
            except ValueError:
                valid = False
        if not valid:
            issues.append("value_type_invalid")
            value = None
        if checking_evidence and valid:
            supplied = evidence.get(path, [])
            if not isinstance(supplied, list) or len(supplied) > 3:
                issues.append("evidence_invalid")
            else:
                for item in supplied:
                    try:
                        reference = Evidence.model_validate(item)
                    except ValueError:
                        issues.append("evidence_invalid")
                        continue
                    matching = [p["content"] for p in pages if p["page_number"] == reference.page_number]
                    if not any(_quote_in_source(reference.quote, content) for content in matching):
                        issues.append("evidence_not_in_source")
                    elif not _supports(value, reference.quote):
                        issues.append("value_not_supported_by_quote")
                    else:
                        refs.append(reference)
                if not refs:
                    issues.append("source_evidence_required")
        status = "invalid" if issues else "found"
        if path in ambiguous:
            issues.append("ambiguous_value")
            status = "ambiguous"
        fields.append(ExtractedField(path=path, value=value, status=status,
                                     evidence=tuple(refs), issues=tuple(dict.fromkeys(issues))))
        return value

    def walk(node, value, path, required=False):
        if len(fields) >= 10000:
            raise InvalidExtraction("The extraction exceeds the supported field count.")
        kind = node["type"]
        if kind == "object" and isinstance(value, dict):
            unknown = set(value) - node["properties"].keys()
            if unknown:
                global_issues.append("unexpected_fields:" + (path or "/"))
            return {name: walk(child, value.get(name), path + "/" + name, name in node.get("required", []))
                    for name, child in node["properties"].items()}
        if kind == "array" and isinstance(value, list):
            if len(value) > node.get("maxItems", 100):
                fields.append(ExtractedField(path=path, value=None, status="invalid", issues=("row_limit_exceeded",)))
                return None
            return [walk(node["items"], item, f"{path}/{index}", True) for index, item in enumerate(value)]
        return field(node, value, path, required)

    normalized = walk(schema, values, "", True)
    if any(path not in visited for path in evidence) or any(path not in visited for path in ambiguous):
        global_issues.append("unknown_evidence_path")
    for item in fields:
        global_issues.extend(f"{item.path}:{issue}" for issue in item.issues)
    return normalized, tuple(fields), tuple(dict.fromkeys(global_issues))


def validate_provider_output(schema, output, parsed):
    if not isinstance(output, dict) or set(output) - {"values", "evidence", "ambiguous"} or "values" not in output:
        raise InvalidExtraction("The extraction response has an unsupported shape.")
    return validate_values(schema, output["values"], pages=source_pages(parsed),
                           evidence=output.get("evidence"), ambiguous=output.get("ambiguous"))
