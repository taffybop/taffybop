"""Offline scoring of persisted extractions against independent source oracles.

No provider is called and no expected value is derived from a model response.
Reports distinguish asset observations from independent source documents, and
never convert missing observations, unknown usage or simulation into live proof.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from pathlib import Path
import re
import unicodedata

from app.product.contracts import ParseResult
from app.product.extraction_models import ExtractionRun
from app.product.extraction_validation import source_pages


class EvaluationError(ValueError):
    pass


def _text(value):
    return " ".join(unicodedata.normalize("NFC", value).split())


def _decimal(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise EvaluationError("A finite numeric measurement is required")
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise EvaluationError("A finite numeric measurement is required") from None
    if not result.is_finite():
        raise EvaluationError("A finite numeric measurement is required")
    return result


def _measurement(value):
    if value is None:
        return None
    result = _decimal(value)
    if result < 0:
        raise EvaluationError("Measurements cannot be negative")
    return result


def _equal(kind, expected, actual):
    if expected is None:
        return actual is None
    if kind == "string":
        return isinstance(actual, str) and _text(expected) == _text(actual)
    if kind == "date":
        if not isinstance(actual, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", actual):
            return False
        try:
            return date.fromisoformat(actual) == date.fromisoformat(expected)
        except ValueError:
            return False
    if kind == "integer":
        return type(actual) is int and actual == expected
    if kind in {"number", "decimal"}:
        if type(actual) not in {int, float, Decimal}:
            return False
        try:
            return _decimal(actual) == _decimal(expected)
        except EvaluationError:
            return False
    if kind == "boolean":
        return type(actual) is bool and actual == expected
    raise EvaluationError("Unsupported oracle field type")


def _independent_pages(source):
    if "pages" in source:
        pages = source["pages"]
        if not isinstance(pages, list) or any(not isinstance(p, dict) or type(p.get("page_number")) is not int
                or p["page_number"] < 1 or not isinstance(p.get("content"), str) for p in pages):
            raise EvaluationError("Independent source pages are invalid")
        return pages
    # Adapter for the frozen PX1 authored corpus; this is the source definition,
    # not parsed/model text. Physical sources in this format are all one page.
    lines = [source.get("title", ""), *source.get("lines", [])]
    table = source.get("table", {})
    lines.extend(" ".join(row) for row in [table.get("headers", []), *table.get("rows", [])])
    lines.extend(source.get("after_table", []))
    return [{"page_number": 1, "content": "\n".join(lines)}]


def _evidence(field, expected, independent, parsed):
    if field is None or not field.evidence:
        return False
    valid_quotes = []
    for reference in field.evidence:
        quote = _text(reference.quote)
        if (not quote or reference.page_number != expected["page"]
                or not any(p["page_number"] == reference.page_number and quote in _text(p["content"]) for p in independent)
                or not any(p["page_number"] == reference.page_number and quote in _text(p["content"]) for p in parsed)):
            return False
        valid_quotes.append(quote)
    candidates = expected.get("candidates", [])
    return all(any(_text(candidate) in quote for quote in valid_quotes) for candidate in candidates)


def _ratio(numerator, denominator):
    return {"passed": numerator, "total": denominator,
            "rate": float(Decimal(numerator) / denominator) if denominator else None}


def _metrics(cases):
    fields = [field for case in cases for field in case["fields"]]
    present = [field for field in fields if field["expected_status"] == "found"]
    absent = [field for field in fields if field["expected_status"] == "missing"]
    ambiguous = [field for field in fields if field["expected_status"] == "ambiguous"]
    rows = [row for case in cases for row in case["rows"]["positions"]]
    table_cases = [case for case in cases if case["rows"]["expected_count"] is not None]
    return {
        "asset_observations": len(cases), "independent_documents": len({case["document_id"] for case in cases}),
        "strict_scalar_match": _ratio(sum(field["strict_match"] for field in fields), len(fields)),
        "present_value_match": _ratio(sum(field["value_match"] for field in present), len(present)),
        "present_strict_match": _ratio(sum(field["strict_match"] for field in present), len(present)),
        "present_coverage": _ratio(sum(not field["abstained"] for field in present), len(present)),
        "incorrect_abstentions": sum(field["abstained"] for field in present),
        "missing_status_value_match": _ratio(sum(field["status_value_match"] for field in absent), len(absent)),
        "ambiguous_status_value_match": _ratio(sum(field["status_value_match"] for field in ambiguous), len(ambiguous)),
        "evidence_pass": _ratio(sum(field["evidence_match"] for field in fields), len(fields)),
        "exact_row_positions": _ratio(sum(row["exact_match"] for row in rows), len(rows)),
        "row_count_errors": sum(case["rows"]["count_error"] for case in table_cases),
        "missing_rows": sum(case["rows"]["missing"] for case in table_cases),
        "extra_rows": sum(case["rows"]["extra"] for case in table_cases),
        "complete_tables": _ratio(sum(case["rows"]["complete"] for case in table_cases), len(table_cases)),
        "critical_wrong_unflagged": sum(case["critical_wrong_unflagged"] for case in cases),
        "review_required": sum(case["review_required"] for case in cases),
        "straight_through_correct": _ratio(sum(case["straight_through_correct"] for case in cases), len(cases)),
        "failed_or_incomplete_runs": sum(not case["completed"] for case in cases),
    }


def _observed_summary(values):
    known = sorted(value for value in values if value is not None)
    if not known:
        return {"known": 0, "unknown": len(values), "sum": None, "median": None, "p95": None}
    middle = len(known) // 2
    median = known[middle] if len(known) % 2 else (known[middle - 1] + known[middle]) / 2
    p95 = known[max(0, (len(known) * 95 + 99) // 100 - 1)]
    return {"known": len(known), "unknown": len(values) - len(known), "sum": str(sum(known)), "median": str(median), "p95": str(p95)}


def _unflagged(run, field):
    return run.status == "succeeded" and (field is None or field.status == "found" and not field.issues)


def _score(asset, oracle, source, observation):
    try:
        run = ExtractionRun.model_validate(observation["extraction"])
        parsed = ParseResult.model_validate(observation["parse_result"])
    except (KeyError, ValueError, TypeError):
        raise EvaluationError("Observation requires valid persisted extraction and parse records") from None
    if (observation.get("source_sha256") != asset["sha256"] or parsed.id != run.parse_result_id
            or parsed.document_id != run.document_id or parsed.raw.sha256 != run.parse_sha256):
        raise EvaluationError("Observation source/parse identities do not match the registered input")
    indexed = {field.path: field for field in run.fields}
    if len(indexed) != len(run.fields):
        raise EvaluationError("An extraction contains duplicate field paths")
    independent, parsed_pages = _independent_pages(source), source_pages(parsed)
    completed = run.status in {"succeeded", "needs_review"}
    values = run.values or {}
    fields = []
    critical = 0
    for expected in oracle["fields"]:
        name = expected["name"]
        actual = values.get(name)
        field = indexed.get("/" + name)
        emitted = name in values and field is not None
        # A public field's value must agree with the run's authoritative values.
        coherent = field is not None and field.value == actual and type(field.value) is type(actual)
        match = emitted and coherent and _equal(expected["type"], expected["value"], actual)
        status_match = emitted and field.status == expected["status"]
        if expected["status"] == "ambiguous":
            status_match = status_match and run.status == "needs_review"
        evidence = _evidence(field, {**expected["evidence"], "candidates": expected.get("candidates", [])}, independent, parsed_pages)
        wrong_unflagged = bool(expected["critical"] and actual is not None and not match and _unflagged(run, field))
        critical += wrong_unflagged
        fields.append({"name": name, "type": expected["type"], "critical": expected["critical"],
            "expected_status": expected["status"], "actual_status": field.status if field else None,
            "emitted": emitted, "abstained": actual is None, "value_match": bool(match),
            "status_value_match": bool(completed and match and status_match), "evidence_match": evidence,
            "strict_match": bool(completed and match and status_match and evidence),
            "critical_wrong_unflagged": wrong_unflagged})
    table = oracle.get("repeating_rows")
    rows = {"expected_count": None, "actual_count": None, "positions": [], "count_error": False,
            "missing": 0, "extra": 0, "complete": True}
    if table:
        expected_rows = table["rows"]
        actual_rows = values.get(table["name"])
        actual_rows = actual_rows if isinstance(actual_rows, list) else []
        rows.update(expected_count=len(expected_rows), actual_count=len(actual_rows),
                    count_error=len(actual_rows) != len(expected_rows),
                    missing=max(0, len(expected_rows) - len(actual_rows)), extra=max(0, len(actual_rows) - len(expected_rows)))
        for index, expected_row in enumerate(expected_rows):
            actual_row = actual_rows[index] if index < len(actual_rows) and isinstance(actual_rows[index], dict) else {}
            exact = completed and set(actual_row) == set(table["columns"])
            column_results = []
            for column in table["columns"]:
                expected, actual = expected_row[column], actual_row.get(column)
                # The initial frozen oracle uses decimal strings for these two
                # columns. New corpora may declare column_types explicitly.
                kind = table.get("column_types", {}).get(column, "integer" if type(expected) is int else "decimal" if column in {"unit_price", "amount"} else "string")
                path = f'/{table["name"]}/{index}/{column}'
                field = indexed.get(path)
                matched = column in actual_row and _equal(kind, expected, actual)
                coherent = field is not None and field.value == actual and type(field.value) is type(actual)
                evidence = _evidence(field, {"page": table["page"]}, independent, parsed_pages)
                accepted = bool(matched and coherent and field.status == "found" and evidence)
                exact = exact and accepted
                wrong = bool(column in table["critical_columns"] and actual is not None and not matched and _unflagged(run, field))
                critical += wrong
                column_results.append({"column": column, "value_match": bool(matched), "evidence_match": evidence,
                                       "strict_match": accepted, "critical_wrong_unflagged": wrong})
            rows["positions"].append({"index": index, "exact_match": bool(exact), "columns": column_results})
        # Extra critical rows are false values too; count each unflagged cell.
        for index in range(len(expected_rows), len(actual_rows)):
            if isinstance(actual_rows[index], dict):
                for column in table["critical_columns"]:
                    field = indexed.get(f'/{table["name"]}/{index}/{column}')
                    if actual_rows[index].get(column) is not None and _unflagged(run, field):
                        critical += 1
        rows["complete"] = not rows["count_error"] and all(row["exact_match"] for row in rows["positions"])
    cost = observation.get("cost", {})
    if not isinstance(cost, dict):
        raise EvaluationError("Cost observations must distinguish observed and estimated values")
    observed_cost = _measurement(cost.get("observed_usd"))
    if observed_cost is not None and (not isinstance(cost.get("evidence_ref"), str) or not cost["evidence_ref"].strip()):
        raise EvaluationError("Observed cost requires a ledger or provider receipt reference")
    estimated_cost = _measurement(cost.get("estimated_usd"))
    timing = observation.get("timing", {})
    if not isinstance(timing, dict) or set(timing) - {"queue_ms", "provider_ms", "total_ms"}:
        raise EvaluationError("Timing must use explicit queue_ms, provider_ms and total_ms")
    timings = {key: _measurement(timing.get(key)) for key in ("queue_ms", "provider_ms", "total_ms")}
    review_required = run.status == "needs_review" or any(field.status in {"invalid", "ambiguous"} or field.issues for field in run.fields)
    return {"asset_id": asset["asset_id"], "document_id": asset["document_id"], "split": asset["split"],
        "family": asset["family"], "modality": asset["media_type"], "extraction_id": str(run.id),
        "model": run.model, "prompt_version": run.prompt_version, "evidence_kind": run.evidence_kind,
        "output_revision": "original", "saved_review_revisions": run.review_revision,
        "completed": completed, "fields": fields, "rows": rows, "critical_wrong_unflagged": critical,
        "review_required": bool(review_required), "straight_through_correct": bool(run.status == "succeeded" and not review_required and all(field["strict_match"] for field in fields) and rows["complete"]),
        "observed_cost_usd": str(observed_cost) if observed_cost is not None else None,
        "estimated_cost_usd": str(estimated_cost) if estimated_cost is not None else None,
        "cost_evidence_ref": cost.get("evidence_ref") if observed_cost is not None else None,
        "timing_ms": {key: str(value) if value is not None else None for key, value in timings.items()}}


def evaluate(manifest: dict, expectations: dict, sources: dict, observations: dict) -> dict:
    if not all(isinstance(value, dict) for value in (manifest, expectations, sources, observations)):
        raise EvaluationError("Evaluation inputs must be objects")
    if (manifest.get("schema_version") != "px-evaluation-manifest/1"
            or expectations.get("schema_version") != "px-evaluation-expectations/1"
            or sources.get("schema_version") != "px-evaluation-sources/1"
            or observations.get("schema_version") != "px-evaluation-observations/1"):
        raise EvaluationError("Unsupported evaluation input schema")
    assets = {asset["asset_id"]: asset for asset in manifest["assets"]}
    oracles = {case["document_id"]: case for case in expectations["cases"]}
    source_map = {source["id"]: source for source in sources["documents"]}
    if len(assets) != len(manifest["assets"]) or len(oracles) != len(expectations["cases"]) or len(source_map) != len(sources["documents"]):
        raise EvaluationError("Duplicate registered assets, sources or expectations")
    for oracle in oracles.values():
        fields = oracle.get("fields")
        if not isinstance(fields, list) or (not fields and not oracle.get("repeating_rows")):
            raise EvaluationError("Each source needs explicit field or row expectations")
        names = [field.get("name") for field in fields]
        if len(set(names)) != len(names):
            raise EvaluationError("Oracle field names must be unique")
        for field in fields:
            evidence = field.get("evidence", {})
            if (not isinstance(field.get("name"), str) or not field["name"]
                    or field.get("type") not in {"string", "date", "decimal", "number", "integer", "boolean"}
                    or field.get("status") not in {"found", "missing", "ambiguous"}
                    or type(field.get("critical")) is not bool
                    or type(evidence.get("page")) is not int or evidence["page"] < 1
                    or not isinstance(evidence.get("quote"), str) or not evidence["quote"]
                    or (field["status"] == "found") != (field.get("value") is not None)):
                raise EvaluationError("Oracle fields require typed values, statuses and independent source evidence")
    splits = defaultdict(set)
    for asset in assets.values():
        document = asset["document_id"]
        if document not in oracles or document not in source_map or asset["split"] not in {"development", "held_out"}:
            raise EvaluationError("Every asset needs an independent oracle, source and split")
        if source_map[document]["split"] != asset["split"] or source_map[document]["family"] != asset["family"]:
            raise EvaluationError("Source and asset split/family disagree")
        splits[document].add(asset["split"])
    if any(len(values) != 1 for values in splits.values()):
        raise EvaluationError("Render siblings cannot cross development and held-out splits")
    rows = observations.get("observations")
    if not isinstance(rows, list):
        raise EvaluationError("Observations must be a list of persisted records")
    seen, results = set(), []
    for observation in rows:
        if not isinstance(observation, dict):
            raise EvaluationError("Each observation must identify persisted records")
        asset_id = observation.get("asset_id")
        if asset_id not in assets or asset_id in seen:
            raise EvaluationError("Each registered asset can appear once per campaign; compare challengers in separate reports")
        seen.add(asset_id)
        asset = assets[asset_id]
        results.append(_score(asset, oracles[asset["document_id"]], source_map[asset["document_id"]], observation))
    groups = {}
    for key in ("split", "family", "modality", "model"):
        groups[key] = {name: _metrics([case for case in results if case[key] == name]) for name in sorted({case[key] for case in results})}
    groups["split_family"] = {f"{split}/{family}": _metrics([case for case in results if case["split"] == split and case["family"] == family])
        for split, family in sorted({(case["split"], case["family"]) for case in results})}
    blockers = []
    if not results:
        blockers.append("no_persisted_observations")
    if any(case["evidence_kind"] == "simulation" for case in results):
        blockers.append("simulation_is_not_live_qualification")
    if any(case["evidence_kind"] == "unverified" for case in results):
        blockers.append("provider_execution_is_unqualified")
    if len(seen) < len(assets):
        blockers.append("registered_asset_coverage_incomplete")
    if manifest.get("coverage") != "representative_release_set":
        blockers.append("corpus_is_selected_claims_only")
    if manifest.get("independent_review_complete") is not True:
        blockers.append("independent_source_review_missing")
    if not any(case["split"] == "held_out" and case["rows"]["expected_count"] is not None for case in results):
        blockers.append("held_out_repeating_rows_unmeasured")
    if not any(case["split"] == "held_out" and case["fields"] for case in results):
        blockers.append("held_out_scalar_fields_unmeasured")
    summary = _metrics(results)
    if summary["critical_wrong_unflagged"]:
        blockers.append("unflagged_wrong_critical_values")
    for name, group in groups["split_family"].items():
        if group["strict_scalar_match"]["rate"] is not None and group["strict_scalar_match"]["rate"] < .98:
            blockers.append("field_target_missed:" + name)
        if group["exact_row_positions"]["rate"] is not None and group["exact_row_positions"]["rate"] < .95:
            blockers.append("row_target_missed:" + name)
    cost = {kind: _observed_summary([_measurement(case[kind + "_cost_usd"]) for case in results]) for kind in ("observed", "estimated")}
    cost["successful_results_with_observed_cost"] = sum(case["completed"] and case["observed_cost_usd"] is not None for case in results)
    successes = sum(case["completed"] for case in results)
    cost["campaign_cost_per_completed_result_usd"] = (str(Decimal(cost["observed"]["sum"]) / successes)
        if successes and cost["observed"]["unknown"] == 0 else None)
    timings = {key: _observed_summary([_measurement(case["timing_ms"][key]) for case in results]) for key in ("queue_ms", "provider_ms", "total_ms")}
    return {"schema_version": "px-evaluation-report/1", "corpus_version": manifest["corpus_version"],
        "scope": "offline_scoring_of_supplied_persisted_records", "independent_document_count": len(splits),
        "registered_asset_count": len(assets), "evaluated_asset_count": len(results),
        "unobserved_assets": sorted(set(assets) - seen), "summary": summary, "groups": groups,
        "cost_usd": cost, "latency_ms": timings, "cases": results,
        "live_qualification_eligible": not blockers, "qualification_blockers": blockers,
        "limitations": ["Textual source evidence and exact oracle agreement do not establish general semantic accuracy.",
            "Asset observations are reported separately from independent source-document counts.",
            "Observed cost references are supplied by the caller; this runner does not query a provider ledger.",
            "Latency uses caller-supplied measured phases, never inferred from queue or result timestamps.",
            "No provider calls or human-review outcomes are manufactured by this evaluator."]}


def _read_json(path):
    try:
        data = path.read_bytes()
        if len(data) > 64 * 1024 * 1024:
            raise EvaluationError("Evaluation input exceeds 64 MiB")
        def reject(value):
            raise ValueError(value)
        def unique(pairs):
            result = {}
            for name, value in pairs:
                if name in result:
                    raise ValueError("Duplicate JSON property")
                result[name] = value
            return result
        payload = json.loads(data, parse_constant=reject, object_pairs_hook=unique)
        if not isinstance(payload, dict):
            raise EvaluationError("Evaluation input must be a JSON object")
        return payload, data
    except (OSError, ValueError, TypeError, UnicodeError):
        raise EvaluationError("Evaluation input could not be read as bounded JSON") from None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--expectations", type=Path, required=True)
    parser.add_argument("--sources", type=Path, required=True)
    parser.add_argument("--observations", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--require-live", action="store_true", help="Exit 2 when evidence is insufficient for live qualification")
    args = parser.parse_args(argv)
    try:
        if args.output.resolve() in {path.resolve() for path in (args.manifest, args.expectations, args.sources, args.observations)}:
            raise EvaluationError("The report cannot overwrite an input or frozen oracle")
        manifest, _ = _read_json(args.manifest)
        expectations, expected_bytes = _read_json(args.expectations)
        sources, source_bytes = _read_json(args.sources)
        observations, _ = _read_json(args.observations)
        if (sha256(expected_bytes).hexdigest() != manifest["expectations_sha256"]
                or sha256(source_bytes).hexdigest() != manifest["source_definitions_sha256"]):
            raise EvaluationError("The frozen oracle/source hashes do not match the manifest")
        report = evaluate(manifest, expectations, sources, observations)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n")
        print(f"Scored {report['evaluated_asset_count']} asset observations; live qualification {'eligible' if report['live_qualification_eligible'] else 'not established'}.")
        return 2 if args.require_live and not report["live_qualification_eligible"] else 0
    except (EvaluationError, KeyError, TypeError) as error:
        print("Evaluation refused: " + str(error))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
